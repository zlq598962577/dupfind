"""M6 程序数据保护：策略、配置、扫描跳过与处置判定（S8/S9/S10）。

核心承诺：
* 硬保护（系统目录）不可配置、不可豁免；
* 软保护（AppData）默认开启，本期没有放行入口；
* Temp 是临时目录而非程序数据：默认不扫描，强制扫描时可清理；
* 组内有程序数据时保留它、只移走普通副本，而不是整组放弃。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from dupfind.config import Config, ConfigError, load_config
from dupfind.contracts import ProtectionVersion
from dupfind.protection import (
    PROTECTION_HARD,
    PROTECTION_PROGRAM_DATA,
    PROTECTION_SOFT,
    ProtectionPolicy,
    default_policy,
    protected_reason,
    protection_category,
    reset_default_policy,
)

from dupfind.exclude import EXCLUSION_PROTECTED_SKIP

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096

#: 固定的一套「用户环境」：不读真实 %LOCALAPPDATA%，否则测试机不同就漂移。
ENV = {
    "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
    "APPDATA": r"C:\Users\me\AppData\Roaming",
    "TEMP": r"C:\Users\me\AppData\Local\Temp",
    "TMP": r"C:\Users\me\AppData\Local\Temp",
}


@pytest.fixture(autouse=True)
def _reset_policy():
    reset_default_policy()
    yield
    reset_default_policy()


def _policy(**overrides) -> ProtectionPolicy:
    return ProtectionPolicy.from_config(overrides.pop("config", None), env=ENV, **overrides)


# ---------------------------------------------------------------------------
# S8：策略本身
# ---------------------------------------------------------------------------


def test_builtin_soft_covers_localappdata_and_roaming():
    policy = _policy()
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\WeChat\config.dat") is not None
    assert policy.soft_reason(r"C:\Users\me\AppData\Roaming\Steam\a.bin") is not None
    assert policy.soft_reason(r"C:\Users\me\Documents\报告.pdf") is None


def test_temp_is_not_program_data():
    """Temp 是临时目录：默认不扫描，但它不是程序数据，强制扫描时可清理。"""
    policy = _policy()
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\Temp\build\a.bin") is None
    assert policy.scan_skip_reason(r"C:\Users\me\AppData\Local\Temp\build") is not None
    assert policy.program_data_reason(r"C:\Users\me\AppData\Local\Temp\a.bin") is None


def test_hard_protection_beats_soft_and_cannot_be_disabled():
    policy = _policy(config=Config(protect_enabled=False))
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\x") is None
    assert policy.scan_skip_reason(r"C:\Users\me\AppData\Local\Temp") is None
    # 硬保护不受 enabled 影响
    assert protected_reason(r"C:\Windows\System32\a.dll", policy=policy) is not None
    assert protected_reason(r"C:\Program Files\app\a.dll", policy=policy) is not None


def test_config_can_only_add_protection():
    config = Config(protect_soft=[r"D:\PortableApps"])
    policy = _policy(config=config)
    assert r"D:\PortableApps" in policy.soft
    # 内置项仍在
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\x") is not None
    assert policy.soft_reason(r"D:\PortableApps\x\a.bin") is not None


def test_exempt_removes_soft_protection():
    config = Config(protect_exempt=[r"C:\Users\me\AppData\Local\TempCache"])
    policy = _policy(config=config)
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\TempCache\a.bin") is None
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\WeChat\a.bin") is not None


def test_protection_version_tracks_policy_content():
    base = _policy().version()
    assert isinstance(base, ProtectionVersion)
    # 同一策略两次调用摘要相同（不含时间戳）
    assert base.same_as(_policy().version())
    changed = _policy(config=Config(protect_soft=[r"D:\Apps"])).version()
    assert not base.same_as(changed)
    assert base.policy_sha256 != changed.policy_sha256


def test_protection_version_changes_when_disabled():
    enabled = _policy().version()
    disabled = _policy(config=Config(protect_enabled=False)).version()
    assert not enabled.same_as(disabled)


def test_summary_is_read_only_and_has_no_override():
    summary = _policy().summary()
    assert summary["allowOverride"] is False
    assert any(path.endswith("AppData\\Local") for path in summary["soft"])
    assert any(path.endswith("Temp") for path in summary["scanSkip"])


def test_protection_category_classification():
    policy = _policy()
    assert protection_category(r"C:\Windows\a.dll", policy) == PROTECTION_HARD
    assert protection_category(r"C:\Users\me\AppData\Local\a.bin", policy) == PROTECTION_SOFT
    # 盘符根的 ProgramData 同时是硬保护目录：硬保护优先，类别是 hard
    assert protection_category(r"C:\ProgramData\a.bin", policy) == PROTECTION_HARD
    # 非盘符根的 ProgramData 只算程序数据（不是系统保护目录）
    assert protection_category(r"D:\SomeApp\ProgramData\a.bin", policy) == PROTECTION_PROGRAM_DATA
    assert protection_category(r"D:\Projects\a.bin", policy) is None


def test_default_policy_uses_process_environment(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"D:\Local")
    monkeypatch.setenv("APPDATA", r"D:\Roaming")
    monkeypatch.setenv("TEMP", r"D:\Local\Temp")
    monkeypatch.setenv("TMP", r"D:\Local\Temp")
    reset_default_policy()
    policy = default_policy()
    assert policy.soft_reason(r"D:\Local\App\a.bin") is not None
    assert policy.soft_reason(r"C:\Users\me\AppData\Local\App\a.bin") is None


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "dupfind.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_config_parses_protect_table(tmp_path):
    path = _write_config(
        tmp_path,
        """
[protect]
soft = ["D:\\\\Apps"]
scanSkip = ["D:\\\\Cache"]
exempt = ["D:\\\\Apps\\\\Keep"]
enabled = false
builtinVersion = 2
""",
    )
    config = load_config(path)
    assert config.protect_soft == [r"D:\Apps"]
    assert config.protect_scan_skip == [r"D:\Cache"]
    assert config.protect_exempt == [r"D:\Apps\Keep"]
    assert config.protect_enabled is False
    assert config.protect_builtin_version == 2


@pytest.mark.parametrize(
    "entry",
    [
        'soft = ["relative\\\\dir"]',
        'soft = ["D:\\\\"]',
        'soft = ["\\\\server\\\\share"]',
        # 策略摘要层会拒绝的写法，配置层必须先拦（否则扫描跑完才 traceback）
        'soft = ["D:\\\\ok\\\\x."]',
        'soft = ["D:\\\\ok\\\\CON"]',
        'soft = ["D:\\\\ok\\\\a:b"]',
    ],
)
def test_config_rejects_invalid_protection_paths(tmp_path, entry):
    path = _write_config(tmp_path, f"[protect]\n{entry}\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_config_normalizes_parent_segments(tmp_path):
    """``..`` 由 normpath 折叠成规约路径，与扫描期用的是同一份。

    用单引号 TOML 字面量：双引号里 ``\\a`` 不是合法转义，测不到配置层逻辑。
    """
    path = _write_config(tmp_path, "[protect]\nsoft = ['D:\\\\a\\\\..\\\\b']\n")
    config = load_config(path)
    assert config.protect_soft == [r"D:\b"]


def test_config_rejects_non_boolean_enabled(tmp_path):
    path = _write_config(tmp_path, '[protect]\nenabled = "yes"\n')
    with pytest.raises(ConfigError):
        load_config(path)


# ---------------------------------------------------------------------------
# S10：扫描注入
# ---------------------------------------------------------------------------


def _scan(root: Path, policy: ProtectionPolicy | None = None, **overrides):
    from dupfind.pipeline import ScanOptions, run_scan

    options = ScanOptions(
        root=str(root),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        cache_path=None,
        protection=policy,
        **overrides,
    )
    return run_scan(options)


def test_scan_skips_builtin_temp_directory(tmp_path):
    """Temp 默认不扫描：这是「不产生噪声」的承诺，且必须计入排除分类。"""
    from fixture_builder import write_file

    # 把扫描根指向「AppData\Local」，Temp 在其下
    local = tmp_path / "AppData" / "Local"
    write_file(local, r"Temp\noise.bin")
    write_file(local, r"App\data.bin")
    policy = ProtectionPolicy(
        soft=(str(local),),
        scan_skip=(str(local / "Temp"),),
        soft_exclude=(str(local / "Temp"),),
    )
    result = _scan(local, policy=policy)
    scanned = {entry.path for entry in result.files}
    # 只比较相对扫描根的路径：临时目录本身就叫 ...\Temp\pytest-of-...
    assert all("\\Temp\\" not in os.path.relpath(path, local) for path in scanned), "Temp 里的文件被扫描了"
    assert any("data.bin" in path for path in scanned)
    assert result.stats.exclusions[EXCLUSION_PROTECTED_SKIP].dirs >= 1


def test_scan_skip_can_be_disabled_with_no_exclude(tmp_path):
    from fixture_builder import write_file

    local = tmp_path / "AppData" / "Local"
    write_file(local, r"Temp\noise.bin")
    policy = ProtectionPolicy(
        soft=(str(local),),
        scan_skip=(str(local / "Temp"),),
        soft_exclude=(str(local / "Temp"),),
    )
    result = _scan(local, policy=policy, no_exclude=True)
    assert any("noise.bin" in entry.path for entry in result.files)


def test_scan_records_protection_in_report_options(tmp_path):
    from fixture_builder import make_copy_pair
    from dupfind.report import build_report

    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    policy = ProtectionPolicy(soft=(str(tmp_path / "App"),))
    from dupfind.pipeline import ScanOptions

    options = ScanOptions(
        root=str(tmp_path),
        config=Config(),
        min_size=1024,
        sample_size=4096,
        threads=1,
        cache_path=None,
        protection=policy,
    )
    result = run_scan_result(options)
    payload = build_report(result.stats, result.groups, options=options.snapshot())
    # 保护策略版本写进 options：报告能回答「当时哪些目录不会被移动」
    assert payload["scan"]["options"]["protection"]["policySha256"]
    assert payload["scan"]["options"]["protection"]["enabled"] is True


def run_scan_result(options):
    from dupfind.pipeline import run_scan

    return run_scan(options)


# ---------------------------------------------------------------------------
# S9：处置判定
# ---------------------------------------------------------------------------


def _file(path: str, *, file_id: str, size: int = SIZE, mtime: float | None = 1_700_000_000.0):
    from dupfind.report import ReportFile

    return ReportFile(
        path=path,
        size_on_disk=size,
        normalized_name=os.path.basename(path),
        mtime=mtime,
        file_id=file_id,
        shared=False,
        unstable=False,
    )


def _group(files, *, size: int = SIZE):
    from dupfind.report import ReportGroup

    return ReportGroup(id=1, status="confirmed", size=size, savings_bytes=size, files=files)


def test_program_data_cluster_is_kept_not_abandoned(tmp_path):
    """组内有一份在 AppData：保留它，只移走普通副本（不是整组放弃）。"""
    from dupfind.apply import plan_group

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    user_copy = str(tmp_path / "downloads" / "cache.dat")
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group([_file(appdata, file_id="0x1"), _file(user_copy, file_id="0x2")])
    keep, removals, problem = plan_group(group, "shortest", policy=policy)
    assert problem is None
    assert keep[0].path == appdata
    assert [item.path for cluster in removals for item in cluster] == [user_copy]


def test_two_program_data_clusters_cannot_be_disposed(tmp_path):
    from dupfind.apply import plan_group

    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group(
        [
            _file(r"C:\Users\me\AppData\Local\a\x.dat", file_id="0x1"),
            _file(r"C:\Users\me\AppData\Local\b\x.dat", file_id="0x2"),
        ]
    )
    keep, removals, problem = plan_group(group, "shortest", policy=policy)
    assert problem is not None and "受保护" in problem
    assert not keep and not removals


def test_explicit_keeper_rejects_moving_program_data(tmp_path):
    """有程序数据簇时，改选普通簇作 keeper 必须被拒（那会把程序数据移走）。

    反过来 —— 选中程序数据簇作 keeper —— 是正确处置，必须允许（见下一个用例）。
    """
    from dupfind.apply import plan_group

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    user_copy = str(tmp_path / "downloads" / "cache.dat")
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group([_file(appdata, file_id="0x1"), _file(user_copy, file_id="0x2")])
    keep, removals, problem = plan_group(group, "shortest", policy=policy, keep_path=user_copy)
    assert problem is not None and "受保护" in problem
    assert not keep


def test_explicit_keeper_may_be_the_protected_cluster(tmp_path):
    """选中受保护簇作 keeper 是正确处置：程序数据留下、普通副本移走。

    预览（build_plan 自动选受保护簇作 keeper）与执行（令牌里就是它）必须
    一致；否则任何含程序数据的组都会「预览成功、执行 plan_changed」。
    """
    import os

    from dupfind.apply import ApplyOptions, build_plan, plan_group
    from dupfind.contracts import ReportFingerprint
    from dupfind.report import ReportDocument, ReportGroup
    from dupfind.web.plan import build_plan_token, current_protection_version, plan_from_token

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    user_copy = r"D:\downloads\cache.dat"
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))

    keep, removals, problem = plan_group(
        _group([_file(appdata, file_id="0x1"), _file(user_copy, file_id="0x2")]),
        "shortest",
        policy=policy,
        keep_path=appdata,
    )
    assert problem is None
    assert keep[0].path == appdata
    assert [item.path for cluster in removals for item in cluster] == [user_copy]

    group = ReportGroup(
        id=1,
        status="confirmed",
        size=SIZE,
        savings_bytes=SIZE,
        files=[_file(appdata, file_id="0x1"), _file(user_copy, file_id="0x2")],
    )
    document = ReportDocument(
        version=1,
        path=os.path.join(r"D:\reports", "r.json"),
        root="D:\\",
        partial=False,
        groups=[group],
        raw_scan={"root": "D:\\"},
    )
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
    assert token.items[0].keep_path == appdata
    rebuilt = plan_from_token(document, token, trash=r"D:\trash", policy=policy)
    assert rebuilt.group_count == 1
    assert rebuilt.groups[0].keep[0].path == appdata


def test_explicit_keeper_selects_user_cluster(tmp_path):
    """用户改选普通副本作保留项：受保护簇仍然不能被移走，那一组因此被跳过。

    这是契约 §13 的语义：keeper 由用户选，但「受保护路径不移动」优先；
    两者冲突时整组不执行（返回问题），绝不悄悄移走程序数据。
    """
    from dupfind.apply import plan_group

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    user_a = str(tmp_path / "a" / "cache.dat")
    user_b = str(tmp_path / "b" / "cache.dat")
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    group = _group(
        [_file(appdata, file_id="0x1"), _file(user_a, file_id="0x2"), _file(user_b, file_id="0x3")]
    )
    keep, removals, problem = plan_group(group, "shortest", policy=policy, keep_path=user_b)
    assert problem is not None and "受保护" in problem
    assert not keep and not removals, "冲突时整组不执行"

    # 没有受保护簇的组，显式 keeper 正常生效
    plain = _group([_file(user_a, file_id="0x2"), _file(user_b, file_id="0x3")])
    keep, removals, problem = plan_group(plain, "shortest", keep_path=user_b)
    assert problem is None
    assert keep[0].path == user_b
    assert {item.path for cluster in removals for item in cluster} == {user_a}


def test_explicit_keeper_must_be_a_report_cluster(tmp_path):
    from dupfind.apply import plan_group

    group = _group(
        [_file(str(tmp_path / "a.bin"), file_id="0x1"), _file(str(tmp_path / "b.bin"), file_id="0x2")]
    )
    keep, removals, problem = plan_group(
        group, "shortest", keep_path=str(tmp_path / "not-in-report.bin")
    )
    assert problem is not None and "不在该组" in problem


def test_build_plan_applies_keep_paths(tmp_path):
    """build_plan 的 keep_paths 逐组生效，未给出的组按策略。"""
    from dupfind.apply import ApplyOptions, build_plan
    from dupfind.report import ReportDocument

    a = _file(str(tmp_path / "a.bin"), file_id="0x1")
    b = _file(str(tmp_path / "b.bin"), file_id="0x2")
    c = _file(str(tmp_path / "c.bin"), file_id="0x3")
    d = _file(str(tmp_path / "d.bin"), file_id="0x4")
    from dupfind.report import ReportGroup

    document = ReportDocument(
        version=1,
        path=tmp_path / "report.json",
        root=str(tmp_path),
        partial=False,
        groups=[
            ReportGroup(id=1, status="confirmed", size=SIZE, savings_bytes=SIZE, files=[a, b]),
            ReportGroup(id=2, status="confirmed", size=SIZE, savings_bytes=SIZE, files=[c, d]),
        ],
        raw_scan={"root": str(tmp_path)},
    )
    options = ApplyOptions(trash_dir=str(tmp_path / "trash"), keep_mode="shortest", dry_run=True)
    plan = build_plan(document, options, keep_paths={1: str(tmp_path / "b.bin")})
    assert plan.group_count == 2
    kept = {group.group_id: group.keep[0].path for group in plan.groups}
    assert kept[1] == str(tmp_path / "b.bin")
    assert kept[2] == str(tmp_path / "c.bin"), "未显式指定的组仍按 shortest"


def test_view_marks_protection(tmp_path):
    """视图必须标出受保护文件，用户才知道为什么它不可移走（M6-S11 的数据基础）。"""
    from dupfind.web.report_view import build_view
    from dupfind.report import ReportDocument, ReportGroup

    appdata = r"C:\Users\me\AppData\Local\WeChat\cache.dat"
    # 视图不访问磁盘；用不含 AppData 的路径，避免被 program-data 分类干扰
    user_copy = r"D:\downloads\cache.dat"
    document = ReportDocument(
        version=1,
        path=tmp_path / "report.json",
        root=str(tmp_path),
        partial=False,
        groups=[
            ReportGroup(
                id=1,
                status="confirmed",
                size=SIZE,
                savings_bytes=SIZE,
                files=[
                    _file(appdata, file_id="0x1"),
                    _file(user_copy, file_id="0x2"),
                ],
            )
        ],
        raw_scan={"root": str(tmp_path)},
    )
    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    view = build_view(document, policy=policy)
    files = {item["path"]: item for item in view["groups"][0]["files"]}
    assert files[appdata]["protection"] == PROTECTION_SOFT
    assert files[appdata]["movable"] is False
    assert files[user_copy]["protection"] is None
    assert files[user_copy]["movable"] is True
    assert view["groups"][0]["movableClusters"] == 1


def test_view_reuses_canonical_cache(tmp_path):
    """视图对同一目录只解析一次真实路径。

    ``protection_category`` 与 ``clusters_with_meta`` 都要 realpath；无缓存时
    每个文件一次，2000 文件实测 4.3s，有缓存 <0.2s。这里断言「同一父目录
    只 realpath 一次」，防止将来又退化成每文件一次。
    """
    import dupfind.safety as safety_module
    from dupfind.web.report_view import build_view
    from dupfind.report import ReportDocument, ReportGroup

    root = tmp_path / "data"
    groups = []
    for index in range(20):
        files = []
        for k in range(2):
            path = root / f"g{index}" / f"f{index}-{k}.bin"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * SIZE)
            files.append(
                _file(str(path), file_id=f"0x{index}{k}", mtime=path.stat().st_mtime)
            )
        groups.append(ReportGroup(id=index + 1, status="confirmed", size=SIZE, savings_bytes=SIZE, files=files))

    document = ReportDocument(
        version=1,
        path=tmp_path / "report.json",
        root=str(root),
        partial=False,
        groups=groups,
        raw_scan={"root": str(root)},
    )

    calls: list[str] = []
    real = safety_module.os.path.realpath

    def counting(path, *args, **kwargs):
        calls.append(str(path))
        return real(path, *args, **kwargs)

    safety_module.os.path.realpath = counting
    try:
        build_view(document)
    finally:
        safety_module.os.path.realpath = real
    # 20 个不同目录，每个目录不应被解析超过 2 次（保护判定 + 隔离区判定）
    assert len(calls) <= 40 * 2, f"realpath 调用过多：{len(calls)}"


def test_program_data_name_is_kept_not_moved():
    """名字像程序数据的目录（自定义位置的 ProgramData）也必须保留。

    软保护只覆盖 %LOCALAPPDATA%/%APPDATA%；自定义位置的 ProgramData 靠目录名
    识别。视图标了「不会移动」，执行层就必须真的不动它，否则卡片与实际
    处置自相矛盾。
    """
    from dupfind.apply import plan_group

    program = r"D:\SomeApp\ProgramData\a.bin"
    ordinary = r"D:\SomeApp\downloads\a.bin"
    group = _group([_file(program, file_id="0x1"), _file(ordinary, file_id="0x2")])
    assert protection_category(program) == PROTECTION_PROGRAM_DATA
    keep, removals, problem = plan_group(group, "shortest")
    assert problem is None
    assert keep[0].path == program, "程序数据目录被当成普通副本移走了"
    assert [item.path for cluster in removals for item in cluster] == [ordinary]


def test_temp_is_never_program_data_even_without_explicit_exclude():
    """直接构造策略（soft_exclude 留空）时，Temp 仍不算程序数据。"""
    import tempfile

    policy = ProtectionPolicy(soft=(r"C:\Users\me\AppData\Local",))
    temp_file = os.path.join(tempfile.gettempdir(), "dupfind-probe.bin")
    assert policy.program_data_reason(temp_file) is None
    assert protected_reason(temp_file, policy=policy) is None

def test_prepared_options_carry_user_protection_policy(tmp_path):
    """执行端上下文必须带上当前保护策略，否则 _precheck 兜底用进程默认。"""
    from types import SimpleNamespace

    from dupfind.web.server import _prepared_options

    policy = ProtectionPolicy(soft=(str(tmp_path / "AppData"),))
    prepared = SimpleNamespace(
        trash_dir=str(tmp_path / "trash"),
        keep_mode="shortest",
        min_savings=0,
        verify_content=True,
        sample_size=0,
        ignore=None,
    )
    options = _prepared_options(prepared, policy)
    assert options.protection is policy


def test_scan_root_inside_temp_only_drops_that_rule(tmp_path):
    """扫描根在 Temp 下时只让 Temp 那条失效，用户另配的 scanSkip 仍生效。"""
    from dupfind.config import Config
    from dupfind.exclude import EXCLUSION_PROTECTED_SKIP, Excluder

    temp_root = tmp_path / "Temp" / "proj"
    temp_root.mkdir(parents=True)
    big_cache = tmp_path / "BigCache"
    big_cache.mkdir()
    policy = ProtectionPolicy(
        scan_skip=(str(tmp_path / "Temp"), str(big_cache)),
        soft=(),
        soft_exclude=(str(tmp_path / "Temp"),),
    )
    excluder = Excluder(Config(), str(temp_root), protection=policy)
    assert excluder.dir_exclusion(str(temp_root), "proj") is None, "扫描根本身不该被跳过"
    found = excluder.dir_exclusion(str(big_cache), "BigCache")
    assert found is not None and found.code == EXCLUSION_PROTECTED_SKIP


def test_cli_scan_maps_protection_contract_error_to_usage(tmp_path, monkeypatch):
    """保护策略摘要拒绝的配置（如 builtinVersion 超范围）不能变成 traceback。

    真实触发点是 ``ScanOptions.snapshot()`` → ``ProtectionVersion.create()``，
    所以直接让 snapshot 抛 ContractError，模拟配置层没拦住的那类写法。
    """
    from typer.testing import CliRunner

    import dupfind.cli as cli_module
    from dupfind.contracts import ContractError, ErrorCode
    from fixture_builder import make_copy_pair
    from harness import isolation_flags

    make_copy_pair(tmp_path, stem="报告", ext=".pdf")
    out = tmp_path / "report.json"

    def boom(self):
        raise ContractError(ErrorCode.CONFIG_INVALID, "protection.builtinVersion 超出允许范围")

    monkeypatch.setattr(cli_module.ScanOptions, "snapshot", boom)
    result = CliRunner().invoke(
        cli_module.app,
        ["scan", str(tmp_path), "--out", str(out), *isolation_flags(tmp_path)],
    )
    assert result.exit_code == 2, (result.exit_code, result.stdout, result.exception)
    assert isinstance(result.exception, SystemExit), "ContractError 不能漏成 traceback"
