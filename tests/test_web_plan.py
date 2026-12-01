"""计划令牌：预览冻结、执行重建、以及执行层的二次安全判定。

这些用例直接对着真实文件系统跑：``plan_from_token`` 会重跑
``plan_group``（受保护路径、隔离区副本、物理簇完整性），用 mock 测不到
那部分结论。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from report_fixtures import SIZE, write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


@pytest.fixture
def data(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    for name in ("报告.pdf", "报告 - 副本.pdf", "报告 - 副本(2).pdf"):
        write_file(root / "docs" / name)
    for name in ("照片.zip", "照片 - 副本.zip"):
        write_file(root / "pics" / name)
    return root


@pytest.fixture
def report_path(tmp_path: Path, data: Path) -> Path:
    return write_report(
        tmp_path,
        [
            [
                data / "docs" / "报告.pdf",
                data / "docs" / "报告 - 副本.pdf",
                data / "docs" / "报告 - 副本(2).pdf",
            ],
            [data / "pics" / "照片.zip", data / "pics" / "照片 - 副本.zip"],
        ],
    )


def _options(trash: Path, **extra):
    from dupfind.apply import ApplyOptions

    base = dict(trash_dir=str(trash), keep_mode="shortest", dry_run=False, assume_yes=True)
    base.update(extra)
    return ApplyOptions(**base)


def _fingerprint(report_path: Path, document):
    from dupfind.contracts import ReportFingerprint

    info = os.stat(report_path)
    return ReportFingerprint(
        path=str(report_path),
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        scan_started_at=document.raw_scan.get("startedAt"),
        sha256=None,
    )


def _token_for(report_path: Path, options, group_ids=None):
    from dupfind.apply import build_plan
    from dupfind.report import load_report
    from dupfind.web.plan import build_plan_token, current_protection_version

    document = load_report(report_path)
    plan = build_plan(document, options, group_ids)
    token = build_plan_token(
        document,
        plan,
        report=_fingerprint(report_path, document),
        protection=current_protection_version(),
    )
    return document, plan, token


# ---------------------------------------------------------------------------
# build_plan_token
# ---------------------------------------------------------------------------


def test_token_covers_every_executable_group(tmp_path, report_path):
    from dupfind.web.plan import build_plan_token, current_protection_version

    document, plan, token = _token_for(report_path, _options(tmp_path / "trash"))
    assert plan.group_count == 2
    assert [item.group_id for item in token.items] == [1, 2]
    assert token.policy == "shortest"
    assert token.protection.same_as(current_protection_version())
    for item, group in zip(token.items, token.groups, strict=True):
        assert group.skipped is None
        assert group.removals, "可执行组必须有待移动文件"
        # keeper 必须属于 keepPaths（契约 §5.2 第 2 条）
        assert item.keep_path in group.keep_paths
        # 保留簇在 shortest 策略下应当是含最短名称的那一份
        assert item.keep_path.endswith(("报告.pdf", "照片.zip"))
    assert build_plan_token is not None


def test_token_refuses_empty_plan(tmp_path, data):
    """没有可执行组时不签发令牌：空令牌无法构造，执行端也无事可做。"""
    from dupfind.apply import build_plan
    from dupfind.contracts import ContractError
    from dupfind.report import load_report
    from dupfind.web.plan import build_plan_token, current_protection_version

    report = write_report(
        tmp_path, [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]], status="suspect"
    )
    document = load_report(report)
    plan = build_plan(document, _options(tmp_path / "trash"))
    assert plan.group_count == 0
    with pytest.raises(ContractError):
        build_plan_token(
            document,
            plan,
            report=_fingerprint(report, document),
            protection=current_protection_version(),
        )


def test_token_rejects_more_than_batch_limit(tmp_path):
    """一次最多 100 组：超过就 batch_limit_exceeded，不能悄悄发 1000 组的令牌。"""
    from dupfind.contracts import ContractError, ErrorCode
    from dupfind.web.plan import MAX_BATCH_GROUPS, build_plan_token, current_protection_version

    assert MAX_BATCH_GROUPS == 100
    root = tmp_path / "many"
    root.mkdir()
    groups = []
    for index in range(MAX_BATCH_GROUPS + 1):
        pair = [
            write_file(root / f"g{index}-a.bin"),
            write_file(root / f"g{index}-b.bin"),
        ]
        groups.append(pair)
    report = write_report(tmp_path, groups)
    from dupfind.apply import build_plan
    from dupfind.report import load_report

    document = load_report(report)
    plan = build_plan(document, _options(tmp_path / "trash"))
    with pytest.raises(ContractError) as caught:
        build_plan_token(
            document,
            plan,
            report=_fingerprint(report, document),
            protection=current_protection_version(),
        )
    assert caught.value.code is ErrorCode.BATCH_LIMIT_EXCEEDED


def test_token_rejects_too_many_paths(tmp_path):
    """路径总数超限必须在签发前报 batch_limit_exceeded。

    留给 PlanToken.create 会抛成 plan_changed（「请重新预览」），而重新预览
    会以同样方式失败 —— 用户陷入死循环。
    """
    from dupfind.apply import DisposalPlan, PlannedGroup
    from dupfind.contracts import MAX_TOKEN_PATHS, ContractError, ErrorCode
    from dupfind.report import load_report
    from dupfind.web.plan import build_plan_token, current_protection_version

    report = write_report(tmp_path, [], name="empty.json")
    document = load_report(report)
    plan = DisposalPlan(mode="shortest")
    # 构造一组，removals 路径数超过上限（用假路径即可，签名阶段只数数量）
    keep = [type("F", (), {"path": r"D:\keep.bin"})()]
    removals = [
        [type("F", (), {"path": rf"D:\r{index}.bin"})()]
        for index in range(MAX_TOKEN_PATHS + 1)
    ]
    plan.groups = [
        PlannedGroup(group_id=1, keep=keep, removals=removals, freed_bytes=1)
    ]
    with pytest.raises(ContractError) as caught:
        build_plan_token(
            document,
            plan,
            report=_fingerprint(report, document),
            protection=current_protection_version(),
        )
    assert caught.value.code is ErrorCode.BATCH_LIMIT_EXCEEDED
    assert caught.value.current["limit"] == MAX_TOKEN_PATHS


def test_protection_version_has_no_timestamp(tmp_path):
    """保护版本只哈希有效策略：两次调用必须相同，否则每次重启旧计划都 409。"""
    from dupfind.web.plan import current_protection_version

    assert current_protection_version().to_dict() == current_protection_version().to_dict()


# ---------------------------------------------------------------------------
# plan_from_token
# ---------------------------------------------------------------------------


def test_plan_from_token_round_trip(tmp_path, report_path):
    from dupfind.web.plan import plan_from_token

    document, plan, token = _token_for(report_path, _options(tmp_path / "trash"))
    rebuilt = plan_from_token(document, token, trash=str(tmp_path / "trash"))
    assert rebuilt.group_count == plan.group_count
    assert rebuilt.file_count == plan.file_count
    assert rebuilt.freed_bytes == plan.freed_bytes
    for original, copy in zip(plan.groups, rebuilt.groups, strict=True):
        assert original.group_id == copy.group_id
        assert [item.path for item in original.keep] == [item.path for item in copy.keep]
        assert [[item.path for item in cluster] for cluster in original.removals] == [
            [item.path for item in cluster] for cluster in copy.removals
        ]


def test_plan_from_token_honours_explicit_keeper(tmp_path, report_path):
    """M4：令牌里的 keeper 是用户改选的结果，重建时按它重算，不按策略另选。

    M2-4 时这里要求「keeper 必须等于策略重算结果」；M4 逐组改选后，用户明确
    选的簇就是计划本身。安全性不靠「与策略一致」，而靠 resolver 对 keeper
    重跑受保护/隔离区/簇完整性判定。
    """
    from dupfind.web.plan import plan_from_token

    document, _, token = _token_for(report_path, _options(tmp_path / "trash"))
    first = token.groups[0]
    # 改选「最长名称的那一簇」作保留项
    other = max(first.removals, key=lambda path: len(os.path.basename(path)))
    rebuilt = plan_from_token(
        document,
        _retoken(token, first.group_id, other),
        trash=str(tmp_path / "trash"),
    )
    planned = next(group for group in rebuilt.groups if group.group_id == first.group_id)
    assert [item.path for item in planned.keep] == [other]
    assert other not in [item.path for cluster in planned.removals for item in cluster]


def test_plan_from_token_rejects_protected_explicit_keeper(tmp_path, report_path):
    """改选成受保护路径时必须拒绝：令牌自洽也不代表能移走程序数据。"""
    import dupfind.web.plan as plan_module
    from dupfind.contracts import ContractError, ErrorCode

    document, _, token = _token_for(report_path, _options(tmp_path / "trash"))
    first = token.groups[0]
    other = max(first.removals, key=lambda path: len(os.path.basename(path)))
    real = plan_module.plan_group

    def fake(
        group,
        mode="shortest",
        trash=None,
        cache=None,
        *,
        keep_path=None,
        policy=None,
        judgement=None,
        remove_paths=None,
    ):
        if keep_path == other:
            return [], [], "拒绝处置受保护路径：测试"
        return real(
            group,
            mode,
            trash=trash,
            cache=cache,
            keep_path=keep_path,
            policy=policy,
            judgement=judgement,
            remove_paths=remove_paths,
        )

    plan_module.plan_group = fake
    try:
        with pytest.raises(ContractError) as caught:
            plan_module.plan_from_token(
                document,
                _retoken(token, first.group_id, other),
                trash=str(tmp_path / "trash"),
            )
    finally:
        plan_module.plan_group = real
    assert caught.value.code is ErrorCode.PLAN_CHANGED


def _retoken(token, group_id: int, keep_path: str):
    """把某组的 keeper 换成 keep_path（keepPaths 换成该簇，removals 为其余）。"""
    from dupfind.contracts import PlanGroup, PlanItem, PlanToken

    target = next(group for group in token.groups if group.group_id == group_id)
    keep_paths = (keep_path,)
    removals = tuple(path for path in (*target.keep_paths, *target.removals) if path != keep_path)
    groups = tuple(
        PlanGroup(group_id=group.group_id, keep_paths=group.keep_paths, removals=group.removals, skipped=None)
        if group.group_id != group_id
        else PlanGroup(group_id=group_id, keep_paths=keep_paths, removals=removals, skipped=None)
        for group in token.groups
    )
    items = tuple(
        PlanItem(group_id=item.group_id, keep_path=keep_path) if item.group_id == group_id else item
        for item in token.items
    )
    return PlanToken.create(
        report=token.report,
        protection=token.protection,
        policy=token.policy,
        items=items,
        groups=groups,
        previewed_at=token.previewed_at,
    )


def test_plan_from_token_rejects_partial_cluster(tmp_path, data):
    """removals 少一个路径（同一簇的硬链接只写了半个）必须拒绝。"""
    from dupfind.contracts import ContractError, ErrorCode, PlanGroup, PlanToken
    from dupfind.web.plan import plan_from_token

    # 一簇两个硬链接路径（同一 fileId），另一簇一个路径；按 shortest 策略
    # 单路径的 c.bin 作 keeper，待移动簇因此含两个硬链接路径。
    pair = data / "link"
    first_link = write_file(pair / "longer-name-a.bin")
    second_link = write_file(pair / "longer-name-b.bin")
    other = write_file(data / "docs" / "c.bin")
    report = write_report(tmp_path, [[first_link, second_link, other]])
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["groups"][0]["files"][1]["fileId"] = payload["groups"][0]["files"][0]["fileId"]
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    document, _, token = _token_for(report, _options(tmp_path / "trash"))
    first = token.groups[0]
    assert len(first.removals) == 2, "测试数据必须让待移动簇含两个硬链接路径"
    shortened = PlanGroup(
        group_id=first.group_id,
        keep_paths=first.keep_paths,
        removals=first.removals[:-1],
        skipped=None,
    )
    tampered = PlanToken.create(
        report=token.report,
        protection=token.protection,
        policy=token.policy,
        items=token.items,
        groups=(shortened, *token.groups[1:]),
        previewed_at=token.previewed_at,
    )
    with pytest.raises(ContractError) as caught:
        plan_from_token(document, tampered, trash=str(tmp_path / "trash"))
    assert caught.value.code is ErrorCode.PLAN_CHANGED


def test_plan_from_token_rejects_trashed_keeper(tmp_path, data):
    """keeper 落在隔离区时，执行层必须改选并拒绝旧计划。

    最危险的形态：报告里的最短名称副本恰好在隔离区，令牌却把它写成 keeper。
    若照令牌执行，活副本会被移进隔离区、隔离区副本反被当成「保留项」，
    随后清空隔离区就把唯一数据删光。
    """
    from dupfind.contracts import ContractError, ErrorCode
    from dupfind.web.plan import plan_from_token

    trash = tmp_path / "trash"
    # 最短名称「a.bin」放在隔离区里，活副本在 data 下
    trashed = write_file(trash / "C" / "old" / "a.bin")
    live = write_file(data / "docs" / "a-longer-name.bin")
    report = write_report(tmp_path, [[trashed, live]])
    # 预览时还不知道隔离区（trash=None），令牌把隔离区那份写成 keeper
    document, _, token = _token_for(report, _options(trash, trash_dir=""))
    assert token.items[0].keep_path == str(trashed)

    with pytest.raises(ContractError) as caught:
        plan_from_token(document, token, trash=str(trash))
    assert caught.value.code is ErrorCode.PLAN_CHANGED


def test_plan_from_token_rejects_protected_removal(tmp_path, monkeypatch):
    """removals 命中受保护路径时 resolver 拒绝该组，重建必须失败。"""
    from dupfind.contracts import ContractError, ErrorCode
    from dupfind.web.plan import plan_from_token

    root = tmp_path / "data"
    root.mkdir()
    keep = write_file(root / "keep.bin")
    move = write_file(root / "move.bin")
    report = write_report(tmp_path, [[keep, move]])
    trash = tmp_path / "trash"
    document, _, token = _token_for(report, _options(trash))

    # 让「待移动」那一簇在解析时变成受保护路径：resolver 会改选它当
    # keeper，与令牌不符。plan_from_token 现在与预览共用 PathJudgement，
    # 所以要打在判定缓存的方法上，而不是 apply 模块的裸函数。
    from dupfind.judgement import PathJudgement

    real = PathJudgement.protected_reason

    def fake(self, path):
        if os.path.normcase(str(path)) == os.path.normcase(str(move)):
            return "测试保护"
        return real(self, path)

    monkeypatch.setattr(PathJudgement, "protected_reason", fake)
    with pytest.raises(ContractError) as caught:
        plan_from_token(document, token, trash=str(trash))
    assert caught.value.code is ErrorCode.PLAN_CHANGED


def test_plan_from_token_honours_preview_ignore_snapshot(tmp_path, data):
    """按预览时的忽略清单重建，而不是磁盘上现在那份。"""
    from dupfind.ignore import IgnoreList
    from dupfind.web.plan import plan_from_token

    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
    )
    ignore = IgnoreList(tmp_path / "ignore.json")
    options = _options(tmp_path / "trash", ignore=ignore)
    document, plan, token = _token_for(report, options)
    rebuilt = plan_from_token(document, token, trash=str(tmp_path / "trash"), ignore=ignore)
    assert rebuilt.group_count == plan.group_count

    # 换成「文档目录被忽略」的快照，簇集合变了 → 必须拒绝
    ignoring = IgnoreList(tmp_path / "ignore2.json", [str(data / "docs")])
    from dupfind.contracts import ContractError

    with pytest.raises(ContractError):
        plan_from_token(document, token, trash=str(tmp_path / "trash"), ignore=ignoring)


def test_plan_requires_confirmation_thresholds(tmp_path):
    from dupfind.apply import DisposalPlan, PlannedGroup
    from dupfind.web.plan import plan_requires_confirmation

    assert plan_requires_confirmation(DisposalPlan()) is False
    at_limit = DisposalPlan()
    # 100 组恰好是业务上限，也是「无法人工核对」的临界点：必须确认
    at_limit.groups = [
        PlannedGroup(group_id=index, keep=[], removals=[], freed_bytes=SIZE) for index in range(1, 101)
    ]
    assert plan_requires_confirmation(at_limit) is True
    below = DisposalPlan()
    below.groups = [
        PlannedGroup(group_id=index, keep=[], removals=[], freed_bytes=SIZE) for index in range(1, 100)
    ]
    assert plan_requires_confirmation(below) is False


# ---------------------------------------------------------------------------
# HTTP：忽略清单 / 处置状态在预览后变化
# ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, web_client):
    from web_fixtures import make_app

    return web_client(make_app(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "dupfind.web.disposal.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )


def _preview(client, report_path: Path, trash: Path, **extra):
    payload = {"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    response = client.post("/api/apply/preview", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _wait(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/disposal/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("处置任务超时未结束")


def test_apply_rejects_ignore_change_after_preview(client, report_path, data, tmp_path):
    """预览后把某目录加入忽略清单，旧计划必须失效。"""
    trash = tmp_path / "trash"
    preview = _preview(client, report_path, trash)
    added = client.post("/api/ignore", json={"path": str(data / "docs")})
    assert added.status_code == 200, added.text

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "plan_changed"
    assert not trash.exists(), "忽略清单变化后不得移动任何文件"


def test_apply_rejects_group_handled_after_preview(client, report_path, tmp_path):
    """预览后把某组标为已忽略，旧计划必须失效。"""
    trash = tmp_path / "trash"
    preview = _preview(client, report_path, trash)
    marked = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 1, "state": "ignored"},
    )
    assert marked.status_code == 200, marked.text

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "plan_changed"
    assert not trash.exists()


def test_apply_busy_trash_does_not_consume_plan(client, report_path, tmp_path):
    """隔离区被占用是「稍后再试」，计划必须还在，用户不必重新预览。"""
    from dupfind.trash import TrashLock

    trash = tmp_path / "trash"
    preview = _preview(client, report_path, trash)
    held = TrashLock(str(trash))
    held.acquire()
    try:
        busy = client.post(
            "/api/apply",
            json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
        )
    finally:
        held.release()
    assert busy.status_code == 409, busy.text
    assert not trash.exists(), "隔离区忙时不得移动任何文件"

    # 锁释放后，同一份计划仍可执行
    ok = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert ok.status_code == 200, ok.text
    assert _wait(client, ok.json()["id"])["state"] == "succeeded"


def test_preview_rejects_partial_report(client, tmp_path, data):
    """partial 报告在预览阶段就被拒：连令牌都不会签发，执行端无从开始。"""
    report = write_report(
        tmp_path, [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]], partial=True
    )
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report), "trash": str(tmp_path / "trash")},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "report_partial"
    assert not (tmp_path / "trash").exists()


def test_preview_rejects_more_than_100_groups(client, tmp_path):
    root = tmp_path / "many"
    root.mkdir()
    groups = []
    for index in range(101):
        groups.append([write_file(root / f"g{index}-a.bin"), write_file(root / f"g{index}-b.bin")])
    report = write_report(tmp_path, groups)
    response = client.post(
        "/api/apply/preview",
        json={
            "reportPath": str(report),
            "trash": str(tmp_path / "trash"),
            "groupIds": list(range(1, 102)),
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "batch_limit_exceeded"


# ---------------------------------------------------------------------------
# /api/tasks 与 /api/reports
# ---------------------------------------------------------------------------


def test_tasks_endpoint_lists_scan_and_disposal(client):
    body = client.get("/api/tasks").json()
    assert body == {"scan": [], "disposal": []}
    assert client.get("/api/tasks", params={"limit": 0}).status_code == 422
    assert client.get("/api/tasks", params={"limit": 101}).status_code == 422


def test_tasks_endpoint_lists_running_apply(client, report_path, tmp_path, monkeypatch):
    import dupfind.web.disposal as disposal_module

    started = __import__("threading").Event()
    release = __import__("threading").Event()

    def blocking_execute(document, plan, options, **kwargs):
        started.set()
        release.wait(10)
        return kwargs["stats"]

    monkeypatch.setattr(disposal_module, "execute_plan", blocking_execute)
    preview = _preview(client, report_path, tmp_path / "trash")
    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert response.status_code == 200, response.text
    assert started.wait(5)
    try:
        tasks = client.get("/api/tasks").json()
        assert [item["kind"] for item in tasks["disposal"]] == ["apply"]
        assert tasks["disposal"][0]["state"] == "running"
    finally:
        release.set()
        _wait(client, response.json()["id"])


def test_reports_endpoint_lists_only_report_json(tmp_path, web_client):
    from web_fixtures import make_app

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    older = write_report(report_dir, [], name="scan-old.json")
    write_report(report_dir, [], name="scan-new.json")
    (report_dir / "scan-new.json.state.json").write_text("{}", encoding="utf-8")
    (report_dir / "notes.txt").write_text("x", encoding="utf-8")
    os.utime(older, (1_700_000_000, 1_700_000_000))

    app = make_app(tmp_path, report_dir=report_dir, ignore_path=tmp_path / "ignore.json")
    with web_client(app) as client:
        body = client.get("/api/reports").json()
    assert body["reportDir"] == str(report_dir)
    assert body["exists"] is True
    names = [item["name"] for item in body["reports"]]
    assert names == ["scan-new.json", "scan-old.json"]
    assert body["total"] == 2
    # mtimeNs 必须是十进制字符串（超过 2^53 的纳秒不能以 JSON 数字进浏览器）
    assert all(isinstance(item["mtimeNs"], str) for item in body["reports"])
    assert body["reports"][0]["path"].endswith("scan-new.json")


def test_reports_endpoint_handles_missing_dir(tmp_path, web_client):
    from web_fixtures import make_app

    app = make_app(tmp_path, report_dir=tmp_path / "nope", ignore_path=tmp_path / "ignore.json")
    with web_client(app) as client:
        body = client.get("/api/reports").json()
        assert body["readable"] is False
        assert body["reason"] == "not_found"
        # 路径存在但不是目录：要区别于「不存在」
        not_dir = client.get("/api/reports").status_code
        assert not_dir == 200
        path_file = tmp_path / "file.txt"
        path_file.write_text("x", encoding="utf-8")
        from dupfind.web.report_index import list_reports

        body2 = list_reports(path_file)
        assert body2["exists"] is True
        assert body2["reason"] == "not_a_directory"
        # HTTP limit 越界由 FastAPI 校验拦下
        assert client.get("/api/reports", params={"limit": 0}).status_code == 422
        assert client.get("/api/reports", params={"limit": 201}).status_code == 422
    assert body["exists"] is False
    assert body["reports"] == []
    assert body["total"] == 0


def test_reports_endpoint_reports_permission_denied(tmp_path, monkeypatch):
    """目录存在但读不了，要和「不存在」分开告诉前端。"""
    from dupfind.web import report_index

    report_dir = tmp_path / "reports"
    report_dir.mkdir()

    def denied(directory):
        raise PermissionError(13, "Access is denied", str(directory))

    monkeypatch.setattr(report_index, "_report_rows", denied)
    body = report_index.list_reports(report_dir)
    assert body["exists"] is True
    assert body["readable"] is False
    assert body["reason"] == "permission_denied"
    assert body["reports"] == []


def test_reports_endpoint_survives_bad_mtime(tmp_path, monkeypatch):
    """单个文件的 mtime 越界（Windows pre-1970）不能让整个列表 500。"""
    from dupfind.web import report_index

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    write_report(report_dir, [], name="a.json")
    monkeypatch.setattr(report_index, "iso_from_mtime", lambda value: (_ for _ in ()).throw(OSError("boom")))
    body = report_index.list_reports(report_dir)
    assert body["reports"][0]["modifiedAt"] is None
    assert body["reports"][0]["mtimeNs"]


def test_reports_endpoint_limit_and_truncation(tmp_path):
    from dupfind.web.report_index import list_reports

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    for index in range(5):
        write_report(report_dir, [], name=f"scan-{index}.json")
    body = list_reports(report_dir, limit=2)
    assert len(body["reports"]) == 2
    assert body["total"] == 5
    assert body["truncated"] is True


def test_report_listing_ignores_state_files_and_dirs(tmp_path):
    from dupfind.web.report_index import list_reports

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    write_report(report_dir, [], name="a.json")
    (report_dir / "a.json.state.json").write_text("{}", encoding="utf-8")
    (report_dir / "sub").mkdir()
    body = list_reports(report_dir)
    assert [item["name"] for item in body["reports"]] == ["a.json"]


def test_report_listing_rejects_bad_limit(tmp_path):
    from dupfind.web.report_index import list_reports

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    write_report(report_dir, [], name="a.json")
    assert len(list_reports(report_dir, limit=0)["reports"]) == 1
    assert list_reports(report_dir, limit=10_000)["limit"] == 200


def test_report_listing_stops_after_scan_cap(tmp_path, monkeypatch):
    """枚举有硬上限：reportDir 被指到大目录时不能把请求卡死。

    上限计的是遍历过的目录项，不是命中的报告数 —— 否则十万个 .tmp
    仍会被全部扫一遍。
    """
    from dupfind.web import report_index

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    for index in range(6):
        write_report(report_dir, [], name=f"scan-{index}.json")
    for index in range(20):
        (report_dir / f"junk-{index}.tmp").write_text("x", encoding="utf-8")
    monkeypatch.setattr(report_index, "MAX_SCAN_ENTRIES", 3)
    body = report_index.list_reports(report_dir, limit=10)
    assert body["truncated"] is True
    assert len(body["reports"]) <= 3


# ---------------------------------------------------------------------------
# 报告指纹一致性
# ---------------------------------------------------------------------------


def test_load_report_snapshot_reads_one_copy(tmp_path):
    """内容与指纹来自同一次读盘：改报告再读，sha256 必须跟着变。"""
    from dupfind.web.report_snapshot import load_report_snapshot

    report = write_report(tmp_path, [], name="report.json")
    snapshot, document = load_report_snapshot(report)
    assert snapshot.fingerprint.sha256
    assert document.path == report
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["scan"]["filesScanned"] = 7
    report.write_text(json.dumps(payload), encoding="utf-8")
    again, _ = load_report_snapshot(report)
    assert again.fingerprint.sha256 != snapshot.fingerprint.sha256


def test_report_age_boundaries(tmp_path):
    """恰好 86400 秒即过期；未来时间 age_unknown。"""
    from dupfind.contracts import FRESHNESS_AGE_UNKNOWN, FRESHNESS_EXPIRED, FRESHNESS_FRESH
    from dupfind.web.report_snapshot import load_report_snapshot

    now = datetime.now(UTC)
    fresh = write_report(
        tmp_path, [], name="fresh.json", started_at=(now - timedelta(seconds=86399)).isoformat()
    )
    expired = write_report(
        tmp_path, [], name="expired.json", started_at=(now - timedelta(seconds=86400)).isoformat()
    )
    future = write_report(
        tmp_path, [], name="future.json", started_at=(now + timedelta(seconds=60)).isoformat()
    )
    naive = write_report(tmp_path, [], name="naive.json", started_at="2026-11-29T10:00:00")
    assert load_report_snapshot(fresh, now=now)[0].freshness == FRESHNESS_FRESH
    assert load_report_snapshot(expired, now=now)[0].freshness == FRESHNESS_EXPIRED
    assert load_report_snapshot(future, now=now)[0].freshness == FRESHNESS_AGE_UNKNOWN
    assert load_report_snapshot(naive, now=now)[0].freshness == FRESHNESS_AGE_UNKNOWN


def test_load_report_snapshot_missing_report_raises_report_missing(tmp_path):
    """报告在 stat 与 open 之间被删：错误码必须是 report_missing，前端才好提示。"""
    from dupfind.contracts import ContractError, ErrorCode
    from dupfind.web.report_snapshot import load_report_snapshot

    report = write_report(tmp_path, [], name="gone.json")
    report.unlink()
    with pytest.raises(ContractError) as caught:
        load_report_snapshot(report)
    assert caught.value.code is ErrorCode.REPORT_MISSING


def test_load_report_snapshot_rejects_invalid_report(tmp_path):
    from dupfind.report import ReportError
    from dupfind.web.report_snapshot import load_report_snapshot

    report = tmp_path / "bad.json"
    report.write_text('{"version": 99}', encoding="utf-8")
    with pytest.raises(ReportError):
        load_report_snapshot(report)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ReportError):
        load_report_snapshot(broken)


def test_unusable_trash_path_is_not_reported_as_busy():
    """隔离区不可用（盘符无效/无权限）不能被当成「被另一个任务占用」。

    否则用户看到「请等它结束后再试」，会一直重试一个根本没有任务的路径。
    """
    from dupfind.trash import TrashBusy, TrashLock

    lock = TrashLock(r"Z:\dupfind-does-not-exist\trash")
    with pytest.raises(OSError) as info:
        lock.acquire()
    assert not isinstance(info.value, TrashBusy), "路径不可用不能被当成「被占用」"


def test_validation_error_uses_contract_body(client):
    """Pydantic 校验失败也要是契约错误体，前端才拿得到 detail.message。"""
    response = client.post("/api/apply", json={"planId": "x", "planToken": "not-a-dict"})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, dict), "不能漏出 FastAPI 默认的数组 detail"
    assert detail["code"] == "config_invalid"
    assert detail["message"]


def test_plan_restore_keeps_original_expiry():
    """claim 后回存不能续期：快过期的计划不能因为回存又活 30 分钟。"""
    from datetime import datetime

    from dupfind.contracts import PlanGroup, PlanItem, PlanToken, ProtectionVersion, ReportFingerprint
    from dupfind.web.gate import PreparedPlan, PreparedPlanStore

    now = [1000.0]
    store = PreparedPlanStore(ttl_seconds=10, max_entries=3, clock=lambda: now[0])
    fingerprint = ReportFingerprint(path=r"D:\x\r.json", size=10, mtime_ns=1, scan_started_at=None, sha256=None)
    protection = ProtectionVersion.create(
        enabled=False, soft=(), scan_skip=(), exempt=(), builtin_version=1
    )
    token = PlanToken.create(
        report=fingerprint,
        protection=protection,
        policy="shortest",
        items=[PlanItem(group_id=1, keep_path=r"D:\x\a.pdf")],
        groups=[
            PlanGroup(
                group_id=1,
                keep_paths=(r"D:\x\a.pdf",),
                removals=(r"D:\x\b.pdf",),
                skipped=None,
            )
        ],
        previewed_at=datetime.now().astimezone(),
    )
    prepared = PreparedPlan(
        token=token,
        report_path=r"D:\x\r.json",
        trash_dir=r"D:\trash",
        keep_mode="shortest",
        min_savings=0,
        verify_content=True,
        group_ids=(1,),
    )
    store.put(prepared)
    expires_at = prepared.expires_at
    now[0] += 8
    claimed = store.claim(prepared.plan_id)
    assert claimed is not None
    assert store.restore(claimed) is True
    assert claimed.expires_at == expires_at, "回存不能重置 TTL"
    now[0] += 3
    assert store.get(prepared.plan_id) is None, "原 TTL 到期后应失效"
