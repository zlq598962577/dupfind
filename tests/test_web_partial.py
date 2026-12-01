"""单文件操作：组内只移走勾选的那几份副本，其余保留。

契约里的 ``PlanGroup.removals`` 本来就是显式路径列表，所以「整组处置」只是
「移走保留项之外全部簇」这一特例；这里验证的是一条更窄的路径：

* 预览时勾选的文件集合被原样写进计划令牌，执行端按令牌重建、逐路径比对；
* 服务端对集合本身做完整性校验（组内 / 整簇 / 非保留 / 非受保护 / 非隔离区 /
  至少留一份），勾错一律 422 ``config_invalid``；
* 令牌与请求/报告对不上仍是 409 ``plan_changed``；
* 旧格式（不带 ``removePaths`` 的整组预览）行为不变。

用例都走真实文件系统与 HTTP：``plan_from_token`` 会重跑 ``plan_group``，
mock 掉磁盘就测不到「预览=执行」这条不变量。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from dupfind.contracts import ContractError, ErrorCode, PlanGroup, PlanToken
from report_fixtures import SIZE, write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, web_client):
    from web_fixtures import make_app

    return web_client(make_app(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        "dupfind.web.server.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """组 1 三份（keeper + 两份副本），组 2 两份。"""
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


def _preview(client, report_path: Path, trash: Path, **extra):
    payload = {"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    return client.post("/api/apply/preview", json=payload)


def _preview_ok(client, report_path: Path, trash: Path, **extra) -> dict:
    response = _preview(client, report_path, trash, **extra)
    assert response.status_code == 200, response.text
    return response.json()


def _apply(client, preview: dict, *, confirm: bool = True):
    return client.post(
        "/api/apply",
        json={"planId": preview.get("planId"), "planToken": preview.get("planToken"), "confirm": confirm},
    )


def _wait(client, task_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/disposal/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.02)
    raise AssertionError("处置任务超时未结束")


def _error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    detail = response.json().get("detail")
    assert isinstance(detail, dict), f"错误体必须是契约形状: {response.text}"
    assert detail["code"] == code, detail
    assert detail["message"], "错误体必须带可展示的原因"
    return detail


def _view(client, report_path: Path) -> dict:
    response = client.get("/api/report", params={"path": str(report_path)})
    assert response.status_code == 200, response.text
    return response.json()


def _group_view(client, report_path: Path, group_id: int) -> dict:
    return {group["id"]: group for group in _view(client, report_path)["groups"]}[group_id]


# ---------------------------------------------------------------------------
# 组内部分处置：预览 → 执行 → 状态
# ---------------------------------------------------------------------------


def test_partial_preview_binds_selected_files(client, report_path, data, tmp_path):
    """只勾一份副本时，预览与令牌都只包含这一份。"""
    trash = tmp_path / "trash"
    body = _preview_ok(
        client,
        report_path,
        trash,
        items=[{"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本(2).pdf")]}],
    )

    assert body["groupCount"] == 1
    assert body["fileCount"] == 1, "只移走勾选的那一份"
    assert body["freedBytes"] == SIZE
    row = body["groups"][0]
    assert row["groupId"] == 1
    assert row["keepPath"] == str(data / "docs" / "报告.pdf")
    assert [item["path"] for item in row["removals"]] == [str(data / "docs" / "报告 - 副本(2).pdf")]

    token = body["planToken"]
    assert token["groups"][0]["removals"] == [str(data / "docs" / "报告 - 副本(2).pdf")]
    assert token["groups"][0]["keepPaths"] == [str(data / "docs" / "报告.pdf")]
    assert token["items"][0]["keepPath"] == str(data / "docs" / "报告.pdf")


def test_partial_apply_moves_only_selected_file(client, report_path, data, tmp_path):
    """执行时只移动预览里勾中的文件，其余两份原样保留。"""
    trash = tmp_path / "trash"
    preview = _preview_ok(
        client,
        report_path,
        trash,
        items=[{"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本(2).pdf")]}],
    )
    response = _apply(client, preview)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["movedFiles"] == 1
    assert task["partialGroupIds"] == [1]
    assert task["handledGroupIds"] == []

    assert (data / "docs" / "报告.pdf").is_file()
    assert (data / "docs" / "报告 - 副本.pdf").is_file()
    assert not (data / "docs" / "报告 - 副本(2).pdf").exists()
    assert (data / "pics" / "照片.zip").is_file(), "未勾选的组不得被处置"


def test_partial_group_stays_disposable_until_finished(client, report_path, data, tmp_path):
    """部分处置后该组必须停在 partial，否则剩下的副本再也清不掉。"""
    trash = tmp_path / "trash"
    first = _preview_ok(
        client,
        report_path,
        trash,
        items=[{"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本(2).pdf")]}],
    )
    task = _wait(client, _apply(client, first).json()["id"])
    assert task["state"] == "succeeded", task

    view = _group_view(client, report_path, 1)
    assert view["disposalState"] == "partial"
    assert view["disposal"]["movedFiles"] == 1

    # 剩下的副本仍可再次预览、再次处置；这一次会走到 handled。
    second = _preview_ok(
        client,
        report_path,
        trash,
        items=[{"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本.pdf")]}],
    )
    assert second["groupCount"] == 1, "partial 组不能被 skip_ids 跳过"
    assert second["fileCount"] == 1
    task = _wait(client, _apply(client, second).json()["id"])
    assert task["state"] == "succeeded", task
    assert task["handledGroupIds"] == [1]
    assert task["partialGroupIds"] == []

    assert (data / "docs" / "报告.pdf").is_file()
    assert not (data / "docs" / "报告 - 副本.pdf").exists()
    assert _group_view(client, report_path, 1)["disposalState"] == "handled"


def test_partial_apply_skips_other_groups_in_batch(client, report_path, data, tmp_path):
    """同一批里可以一组部分处置、另一组整组处置。"""
    trash = tmp_path / "trash"
    preview = _preview_ok(
        client,
        report_path,
        trash,
        items=[
            {"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本.pdf")]},
            {"groupId": 2},
        ],
    )
    assert preview["groupCount"] == 2
    assert preview["fileCount"] == 2
    task = _wait(client, _apply(client, preview).json()["id"])
    assert task["state"] == "succeeded", task
    assert task["movedFiles"] == 2
    assert task["partialGroupIds"] == [1]
    assert task["handledGroupIds"] == [2]
    assert (data / "docs" / "报告 - 副本(2).pdf").is_file(), "组 1 未勾选的那份必须留着"
    assert not (data / "pics" / "照片 - 副本.zip").exists()


# ---------------------------------------------------------------------------
# 服务端完整性校验（勾错 → 422 config_invalid）
# ---------------------------------------------------------------------------


def _expect_rejected(client, report_path, tmp_path, items) -> dict:
    trash = tmp_path / "trash"
    response = _preview(client, report_path, trash, items=items)
    detail = _error(response, 422, "config_invalid")
    assert not trash.exists(), "勾选不合法时不得开始任何处置"
    return detail


def test_rejects_selecting_every_cluster(client, report_path, data, tmp_path):
    """组内全部勾选（含保留项）必须拒绝：至少保留一份。"""
    detail = _expect_rejected(
        client,
        report_path,
        tmp_path,
        [
            {
                "groupId": 1,
                "removePaths": [
                    str(data / "docs" / "报告.pdf"),
                    str(data / "docs" / "报告 - 副本.pdf"),
                    str(data / "docs" / "报告 - 副本(2).pdf"),
                ],
            }
        ],
    )
    assert "保留项" in detail["message"]


def test_rejects_empty_selection(client, report_path, tmp_path):
    """显式给出空列表等于「什么都不移」，是请求级错误而不是静默跳过。"""
    detail = _expect_rejected(client, report_path, tmp_path, [{"groupId": 1, "removePaths": []}])
    assert "没有勾选" in detail["message"]


def test_rejects_path_from_other_group(client, report_path, data, tmp_path):
    """跨组混入：组 1 的勾选里出现组 2 的路径。"""
    detail = _expect_rejected(
        client,
        report_path,
        tmp_path,
        [{"groupId": 1, "removePaths": [str(data / "pics" / "照片 - 副本.zip")]}],
    )
    assert "不在该组中" in detail["message"]


def test_rejects_path_outside_report(client, report_path, tmp_path):
    detail = _expect_rejected(
        client,
        report_path,
        tmp_path,
        [{"groupId": 1, "removePaths": [str(tmp_path / "elsewhere.bin")]}],
    )
    assert "不在该组中" in detail["message"]


def test_rejects_duplicate_paths(client, report_path, data, tmp_path):
    path = str(data / "docs" / "报告 - 副本.pdf")
    detail = _expect_rejected(
        client, report_path, tmp_path, [{"groupId": 1, "removePaths": [path, path]}]
    )
    assert "重复" in detail["message"]


def test_rejects_selecting_keeper(client, report_path, data, tmp_path):
    """勾中按策略要保留的那一份：既不能移走，也不能悄悄换一个 keeper。"""
    detail = _expect_rejected(
        client,
        report_path,
        tmp_path,
        [{"groupId": 1, "removePaths": [str(data / "docs" / "报告.pdf")]}],
    )
    assert "保留项" in detail["message"]


def test_rejects_half_of_hardlink_cluster(client, report_path, data, tmp_path):
    """硬链接簇必须整簇移动：只勾其中一个路径就是拆半，必须拒绝。"""
    pair = data / "link"
    first_link = write_file(pair / "longer-name-a.bin")
    second_link = write_file(pair / "longer-name-b.bin")
    other = write_file(data / "docs" / "c.bin")
    report = write_report(tmp_path, [[first_link, second_link, other]], name="links.json")
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["groups"][0]["files"][1]["fileId"] = payload["groups"][0]["files"][0]["fileId"]
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    detail = _expect_rejected(
        client, report, tmp_path, [{"groupId": 1, "removePaths": [str(first_link)]}]
    )
    assert "整簇" in detail["message"]

    # 整簇勾选是合法的：两条路径一起移走，短名的 c.bin 保留。
    body = _preview_ok(
        client,
        report,
        tmp_path / "trash",
        items=[{"groupId": 1, "removePaths": [str(first_link), str(second_link)]}],
    )
    assert body["fileCount"] == 2
    assert body["groups"][0]["keepPath"] == str(other)


def test_rejects_selecting_protected_copy(tmp_path, web_client):
    """受保护副本只能保留：它被 resolver 强制选作 keeper，勾它即被拒绝。"""
    from dupfind.config import Config
    from web_fixtures import make_app

    sensitive = tmp_path / "sensitive"
    root = tmp_path / "data2"
    root.mkdir()
    protected = write_file(sensitive / "app-config.bin")
    normal = write_file(root / "app-config - 副本.bin")
    report = write_report(tmp_path, [[protected, normal]], name="protected.json")

    app = make_app(tmp_path, config=Config(protect_soft=[str(sensitive)]))
    with web_client(app) as client:
        response = _preview(client, report, tmp_path / "trash",
                            items=[{"groupId": 1, "removePaths": [str(protected)]}])
        detail = _error(response, 422, "config_invalid")
        assert "保留项" in detail["message"]
        assert protected.is_file() and normal.is_file()
        assert not (tmp_path / "trash").exists()

        # 反向：勾普通副本是合法的，受保护原件留下。
        body = _preview_ok(
            client, report, tmp_path / "trash",
            items=[{"groupId": 1, "removePaths": [str(normal)]}],
        )
        assert body["groups"][0]["keepPath"] == str(protected)
        assert body["fileCount"] == 1


# ---------------------------------------------------------------------------
# 令牌与文件集合不匹配 → plan_changed
# ---------------------------------------------------------------------------


def test_tampered_removal_set_is_rejected(client, report_path, data, tmp_path):
    """把令牌里的待移动文件换成另一份并重算摘要：与预览保存的那份不同即拒绝。"""
    trash = tmp_path / "trash"
    preview = _preview_ok(
        client,
        report_path,
        trash,
        items=[{"groupId": 1, "removePaths": [str(data / "docs" / "报告 - 副本(2).pdf")]}],
    )
    original = PlanToken.from_dict(preview["planToken"])
    first = original.groups[0]
    swapped = PlanGroup(
        group_id=first.group_id,
        keep_paths=first.keep_paths,
        removals=(str(data / "docs" / "报告 - 副本.pdf"),),
        skipped=None,
    )
    forged = PlanToken.create(
        report=original.report,
        protection=original.protection,
        policy=original.policy,
        items=original.items,
        groups=(swapped, *original.groups[1:]),
        previewed_at=original.previewed_at,
    )
    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": forged.to_dict(), "confirm": True},
    )
    _error(response, 409, "plan_changed")
    assert not trash.exists(), "令牌与预览不一致时不得移动任何文件"


def test_plan_from_token_rejects_removals_outside_group(tmp_path, data):
    """令牌的 removals 指向报告里不存在的路径：重建时必须 plan_changed。

    契约只保证「路径形状合法、不同组不重复」，组归属由执行层的 resolver
    判定；这里构造一份自洽但指向组外路径的令牌，验证第二道防线。
    """
    from dupfind.web.plan import plan_from_token

    document, _, token = _token_for(tmp_path, data)
    first = token.groups[0]
    forged_group = PlanGroup(
        group_id=first.group_id,
        keep_paths=first.keep_paths,
        removals=(str(tmp_path / "not-in-report.bin"),),
        skipped=None,
    )
    forged = PlanToken.create(
        report=token.report,
        protection=token.protection,
        policy=token.policy,
        items=token.items,
        groups=(forged_group, *token.groups[1:]),
        previewed_at=token.previewed_at,
    )
    with pytest.raises(ContractError) as caught:
        plan_from_token(document, forged, trash=str(tmp_path / "trash"))
    assert caught.value.code is ErrorCode.PLAN_CHANGED


def test_plan_group_rejects_removal_of_keeper(tmp_path, data):
    """保留项不能出现在待移动集合里；契约层与 resolver 各自都会拒绝。"""
    from dupfind.apply import RemovalSelectionError, build_plan
    from dupfind.report import load_report

    report = write_report(
        tmp_path,
        [
            [
                data / "docs" / "报告.pdf",
                data / "docs" / "报告 - 副本.pdf",
                data / "docs" / "报告 - 副本(2).pdf",
            ]
        ],
        name="keeper.json",
    )
    document = load_report(report)
    options = _options(tmp_path / "trash")
    with pytest.raises(RemovalSelectionError) as caught:
        build_plan(
            document,
            options,
            remove_paths={1: (str(data / "docs" / "报告.pdf"),)},
        )
    assert "保留项" in str(caught.value)


# ---------------------------------------------------------------------------
# 旧格式兼容：不带 removePaths 的预览仍是整组处置
# ---------------------------------------------------------------------------


def test_legacy_preview_still_removes_whole_group(client, report_path, data, tmp_path):
    """旧请求形状（只有 groupId / 旧 groupIds）不携带 removePaths：整组处置不变。"""
    trash = tmp_path / "trash"
    legacy_items = _preview_ok(client, report_path, trash, items=[{"groupId": 1}])
    assert legacy_items["fileCount"] == 2, "未给 removePaths 时移走保留项之外的全部副本"
    assert legacy_items["planToken"]["groups"][0]["removals"] == sorted(
        [str(data / "docs" / "报告 - 副本.pdf"), str(data / "docs" / "报告 - 副本(2).pdf")]
    )

    legacy_ids = _preview_ok(client, report_path, trash, groupIds=[1])
    assert legacy_ids["fileCount"] == 2
    assert legacy_ids["planToken"]["groups"][0]["removals"] == legacy_items["planToken"]["groups"][0]["removals"]

    task = _wait(client, _apply(client, legacy_items).json()["id"])
    assert task["state"] == "succeeded", task
    assert task["handledGroupIds"] == [1], "整组处置完成，不是 partial"
    assert task["partialGroupIds"] == []
    assert (data / "docs" / "报告.pdf").is_file()
    assert not (data / "docs" / "报告 - 副本.pdf").exists()
    assert not (data / "docs" / "报告 - 副本(2).pdf").exists()


def test_legacy_token_from_before_partial_support_still_validates(tmp_path, data):
    """旧令牌（removals 恰为全部非保留簇）在新语义下仍能验签、重建。"""
    from dupfind.web.plan import plan_from_token

    document, plan, token = _token_for(tmp_path, data)
    # 旧格式的令牌就是整组处置；重建结果必须与预览计划一致。
    rebuilt = plan_from_token(document, token, trash=str(tmp_path / "trash"))
    assert [group.group_id for group in rebuilt.groups] == [group.group_id for group in plan.groups]
    assert all(group.complete for group in rebuilt.groups), "整组处置应标为 complete"


def test_whole_group_token_with_trash_copy_still_rebuilds(tmp_path):
    """整组处置的令牌含「已在隔离区的副本」时仍能重建。

    整组预览会把隔离区里的副本也列进待移动集合（执行时按「源文件已位于
    trash」跳过）；若执行端把这种整组令牌当成显式勾选，就会以「隔离区副本
    不能移动」拒绝它，旧令牌从此永远 409。
    """
    from dupfind.web.plan import plan_from_token

    trash = tmp_path / "trash"
    live = write_file(tmp_path / "data" / "docs" / "thesis.docx")
    trashed = write_file(trash / "C" / "backup" / "thesis.docx")
    report = write_report(tmp_path, [[live, trashed]], name="trash-copy.json")
    document, plan, token = _token_for_report(report, trash)

    assert len(token.groups[0].removals) == 1
    assert token.groups[0].removals[0] == str(trashed)
    rebuilt = plan_from_token(document, token, trash=str(trash))
    assert [item.path for cluster in rebuilt.groups[0].removals for item in cluster] == [str(trashed)]
    assert rebuilt.groups[0].complete is True


# ---------------------------------------------------------------------------
# 计划层辅助：与 test_web_plan 同口径构造令牌
# ---------------------------------------------------------------------------


def _options(trash: Path):
    from dupfind.apply import ApplyOptions

    return ApplyOptions(trash_dir=str(trash), keep_mode="shortest", dry_run=False, assume_yes=True)


def _token_for(tmp_path: Path, data: Path):
    """为 ``data`` 两组写一份报告并生成整组处置的令牌。"""
    report = write_report(
        tmp_path,
        [
            [
                data / "docs" / "报告.pdf",
                data / "docs" / "报告 - 副本.pdf",
                data / "docs" / "报告 - 副本(2).pdf",
            ],
            [data / "pics" / "照片.zip", data / "pics" / "照片 - 副本.zip"],
        ],
        name="token.json",
    )
    return _token_for_report(report, tmp_path / "trash")


def _token_for_report(report: Path, trash: Path):
    """按给定报告生成整组处置的计划与令牌（``trash`` 参与隔离区判定）。"""
    from dupfind.apply import build_plan
    from dupfind.contracts import ReportFingerprint
    from dupfind.report import load_report
    from dupfind.web.plan import build_plan_token, current_protection_version

    document = load_report(report)
    plan = build_plan(document, _options(trash))
    info = report.stat()
    fingerprint = ReportFingerprint(
        path=str(report),
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        scan_started_at=document.raw_scan.get("startedAt"),
        sha256=None,
    )
    token = build_plan_token(
        document,
        plan,
        report=fingerprint,
        protection=current_protection_version(),
    )
    return document, plan, token
