"""负向用例：``/api/apply/preview`` 与 ``/api/apply`` 的拒绝路径。

本文件补齐第 4 批收口要求的负向覆盖，重点在 **planToken 全链路**：预览载荷
校验、执行端令牌校验、以及「预览之后世界变了」的各类 409。每一条都断言
具体 HTTP 状态码与契约错误码（``response.json()["detail"]["code"]``），只断言
4xx 不算完成。

与既有用例的分工（避免同一失败路径换皮）：

* ``tests/test_web_plan.py`` 已覆盖：partial 预览、显式 ``groupIds`` 超 100 组、
  预览后忽略清单/组状态变化（``plan_changed``）、隔离区忙不消耗计划。
* ``tests/test_web_disposal.py`` 已覆盖：空 body 执行、未知 planId、keeper 篡改
  （digest 校验）、同一计划执行两次、报告 size 变化（``report_changed``）、
  报告被删除（``report_missing``）、keep 枚举非法、报告过期。
* ``tests/test_m4_preview_reveal.py`` 已覆盖：``items`` 重复组、keeper 不在组内
  时的 ``invalid_keeper`` 预览码。

本文件因此选择不同分支：默认全选超限、同 size/mtime 的内容变化（sha256 分支）、
令牌自洽但 report 指纹被换（``_payload_matches`` 分支）、计划被容量淘汰、
keeper 预览后被删/被改的执行语义等。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dupfind.contracts import PlanToken, ReportFingerprint
from dupfind.web.gate import GATE_MAX_PLANS
from report_fixtures import SIZE, write_file, write_report
from web_fixtures import WEB_BASE_URL, WEB_CLIENT_HEADERS

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, web_client):
    """带独立报告目录与忽略清单的 Web 客户端；``client.app`` 可直接访问。"""
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    return web_client(app)


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path: Path):
    """不传 trash 时也不要在真实盘符根上探测/创建默认隔离区。"""
    monkeypatch.setattr(
        "dupfind.web.server.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """三个同内容文件构成一组（keeper + 两个待移动文件）。"""
    root = tmp_path / "data"
    root.mkdir()
    for name in ("报告.pdf", "报告 - 副本.pdf", "报告 - 副本(2).pdf"):
        write_file(root / "docs" / name)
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
            ]
        ],
    )


def _preview(client, report_path: Path | str, trash: Path | str, **extra) -> dict:
    payload = {"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    response = client.post("/api/apply/preview", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _apply(client, preview: dict, *, confirm: bool = True):
    return client.post(
        "/api/apply",
        json={
            "planId": preview.get("planId"),
            "planToken": preview.get("planToken"),
            "confirm": confirm,
        },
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
    """断言状态码与契约错误码，并验证错误体形状。"""
    assert response.status_code == status, response.text
    detail = response.json().get("detail")
    assert isinstance(detail, dict), f"错误体必须是契约形状: {response.text}"
    assert detail.get("code") == code, response.text
    assert detail.get("message"), "契约错误必须带 message"
    assert "current" in detail, "契约错误体必须始终包含 current 键"
    return detail


def _keeper_and_removals(preview: dict) -> tuple[Path, list[Path]]:
    token = preview["planToken"]
    keeper = Path(token["items"][0]["keepPath"])
    removals = [Path(path) for path in token["groups"][0]["removals"]]
    return keeper, removals


def _nonexistent_drive() -> str:
    """找一个本机不存在的盘符，用于构造「隔离区不可用」的路径。"""
    for letter in "ZYXWVUTSRQPONMLKJIHGFED":
        if not os.path.exists(f"{letter}:\\"):
            return f"{letter}:"
    pytest.skip("本机所有盘符都存在，无法构造无效盘符隔离区")


# ---------------------------------------------------------------------------
# A. 预览载荷校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({}, "Field required"),
        ({"reportPath": ""}, "at least 1 character"),
    ],
    ids=["缺少-reportPath", "reportPath-为空串"],
)
def test_preview_rejects_missing_or_empty_report_path(client, tmp_path, overrides, fragment):
    """reportPath 是必填非空字段：Pydantic 的两种拒绝分支都不能漏成数组 detail。"""
    payload = {"trash": str(tmp_path / "trash"), **overrides}
    response = client.post("/api/apply/preview", json=payload)
    detail = _error(response, 422, "config_invalid")
    assert fragment in detail["message"]


def test_preview_rejects_missing_report_file(client, tmp_path):
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(tmp_path / "missing.json"), "trash": str(tmp_path / "trash")},
    )
    _error(response, 404, "report_missing")


def test_preview_rejects_directory_named_as_json(client, tmp_path):
    """目录即使叫 *.json 也不是报告：必须报 report_missing，而不是 500。"""
    directory = tmp_path / "dir.json"
    directory.mkdir()
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(directory), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 404, "report_missing")
    assert "不是文件" in detail["message"]


def test_preview_rejects_non_json_report(client, tmp_path):
    """报告扩展名不是 .json：在解析之前就拒绝，错误码是 report_invalid。"""
    text = tmp_path / "report.txt"
    text.write_text("x", encoding="utf-8")
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(text), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 422, "report_invalid")
    assert ".json" in detail["message"]


def test_preview_rejects_broken_json_report(client, tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{broken", encoding="utf-8")
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(broken), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 422, "report_invalid")
    assert "JSON" in detail["message"]


def test_preview_rejects_unsupported_report_version(client, tmp_path):
    version = tmp_path / "version.json"
    version.write_text(
        json.dumps({"version": 2, "scan": {"root": str(tmp_path)}, "groups": []}),
        encoding="utf-8",
    )
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(version), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 422, "report_invalid")
    assert "版本" in detail["message"]


@pytest.mark.parametrize(
    ("kind", "fragment"),
    [
        ("unc", "本地绝对路径"),
        ("dotdot", "'..' 逃逸"),
    ],
    ids=["UNC-报告文件路径", "父目录逃逸-报告文件路径"],
)
def test_preview_rejects_illegal_report_entry_path(client, tmp_path, data, report_path, kind, fragment):
    """报告里的文件路径非法时整份报告被拒绝（build_plan 的路径预校验）。

    UNC 与 ``..`` 走 ``validate_source_path`` 的两个不同拒绝分支；同一份报告
    里只要有一个路径非法，预览就不签发令牌，磁盘零变化。
    """
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    if kind == "unc":
        payload["groups"][0]["files"][0]["path"] = r"\\server\share\报告.pdf"
    else:
        payload["groups"][0]["files"][0]["path"] = str(data / "docs" / ".." / ".." / "escape.pdf")
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 422, "report_invalid")
    assert fragment in detail["message"]
    assert not (tmp_path / "trash").exists()


def test_preview_rejects_partial_report_before_expiry(client, tmp_path, data):
    """partial 检查先于时效检查：扫描未完成的报告不能被当成「过期」重扫。"""
    stale = datetime.now().astimezone() - timedelta(hours=25)
    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
        name="partial-old.json",
        partial=True,
        started_at=stale.isoformat(),
    )
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report), "trash": str(tmp_path / "trash")},
    )
    _error(response, 409, "report_partial")


def test_preview_rejects_report_without_started_at(client, tmp_path, data):
    """startedAt 缺失 → freshness=age_unknown，清理入口必须关闭。"""
    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
        name="no-started.json",
    )
    payload = json.loads(report.read_text(encoding="utf-8"))
    del payload["scan"]["startedAt"]
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 409, "report_expired")
    assert detail["current"]["freshness"] == "age_unknown"


def test_preview_rejects_report_started_in_future(client, tmp_path, data):
    """startedAt 在未来同样无法确认时效：age_unknown，不是 fresh。"""
    future = datetime.now().astimezone() + timedelta(minutes=5)
    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
        name="future.json",
        started_at=future.isoformat(),
    )
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 409, "report_expired")
    assert detail["current"]["freshness"] == "age_unknown"


@pytest.mark.parametrize(
    "trash",
    ["relative-trash", r"\\server\share\trash"],
    ids=["隔离区-相对路径", "隔离区-UNC"],
)
def test_preview_rejects_non_local_trash(client, report_path, trash):
    """隔离区必须是本地绝对路径：相对路径与 UNC 走两个不同的形态拒绝分支。"""
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": trash},
    )
    detail = _error(response, 422, "config_invalid")
    assert detail["current"]["trash"] == trash


def test_preview_rejects_report_being_rewritten(client, report_path, tmp_path, monkeypatch):
    """两次 stat 不一致说明报告正在被扫描任务写入：409 report_changing，稍后重试。"""
    from dupfind.web import report_snapshot

    real = report_snapshot._stat_once
    calls = {"count": 0}

    def flaky_stat(path):
        calls["count"] += 1
        size, mtime = real(path)
        # 偶数次（读取后的复核）报告大小多 1 字节，模拟扫描任务正在落盘
        return (size + 1, mtime) if calls["count"] % 2 == 0 else (size, mtime)

    monkeypatch.setattr(report_snapshot, "_stat_once", flaky_stat)
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": str(tmp_path / "trash")},
    )
    _error(response, 409, "report_changing")
    assert not (tmp_path / "trash").exists()


def test_preview_with_unknown_group_ids_issues_no_token(client, report_path, tmp_path):
    """选择里没有任何真实组：预览 200、计划为空、不签发令牌。"""
    body = _preview(client, report_path, tmp_path / "trash", groupIds=[999])
    assert body["groupCount"] == 0
    assert body["fileCount"] == 0
    assert body["planId"] is None
    assert body["planToken"] is None
    assert not (tmp_path / "trash").exists()


def test_preview_with_only_unconfirmed_groups_issues_no_token(client, tmp_path, data):
    """全部组都不是 confirmed：预览照常返回，但 skipped 里给出「非确认组」且无令牌。"""
    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
        name="suspect.json",
        status="suspect",
    )
    body = _preview(client, report, tmp_path / "trash")
    assert body["groupCount"] == 0
    assert body["planId"] is None
    assert body["planToken"] is None
    assert body["skippedByReason"] == [{"reason": "非确认组", "groups": 1}]


def test_preview_rejects_more_than_batch_limit_without_explicit_selection(client, tmp_path):
    """不传 groupIds 时默认全选：101 组同样要撞上 100 组业务上限。

    显式 ``groupIds`` 超限由 ``_selection`` 拒绝（已由 test_web_plan 覆盖）；
    这里是默认全选分支，拒绝发生在 ``build_plan_token`` 签发前。
    """
    root = tmp_path / "many"
    root.mkdir()
    groups = []
    for index in range(101):
        groups.append(
            [write_file(root / f"g{index}-a.bin"), write_file(root / f"g{index}-b.bin")]
        )
    report = write_report(tmp_path, groups, name="many.json")

    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report), "trash": str(tmp_path / "trash")},
    )
    detail = _error(response, 422, "batch_limit_exceeded")
    assert detail["current"] == {"groups": 101, "limit": 100}
    assert not (tmp_path / "trash").exists()


# ---------------------------------------------------------------------------
# B/C. 执行端：令牌、报告、忽略清单、keeper 与隔离区的变化
# ---------------------------------------------------------------------------


def test_apply_rejects_token_missing_digest(client, report_path, tmp_path):
    """令牌结构损坏（缺 digest）在 from_dict 阶段被拒成 plan_changed。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    token = json.loads(json.dumps(preview["planToken"]))
    del token["digest"]

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": token, "confirm": True},
    )
    detail = _error(response, 409, "plan_changed")
    assert "digest" in detail["message"]
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_token_with_wrong_kind(client, report_path, tmp_path):
    """把 kind 改成 restore_token：令牌自洽性校验失败，绝不能拿来执行处置。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    token = json.loads(json.dumps(preview["planToken"]))
    token["kind"] = "restore_token"

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": token, "confirm": True},
    )
    detail = _error(response, 409, "plan_changed")
    assert "kind" in detail["message"]


def test_apply_rejects_expired_plan(client, report_path, tmp_path):
    """服务端预置计划超过 TTL（30 分钟）后失效：preview_required。

    直接把预置计划的 ``expires_at`` 拨到过去，等价于用户核对半小时后才点执行。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    prepared = client.app.state.plans._plans[preview["planId"]]
    prepared.expires_at = 0.0

    response = _apply(client, preview)
    _error(response, 409, "preview_required")
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_report_changed_with_same_size_and_mtime(client, report_path, tmp_path):
    """报告被原地覆盖但 size/mtime 都不变：sha256 分支必须拦住。

    只比 size+mtime 的实现会放行这类覆盖；这里验证报告指纹的 sha256 参与比较。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    stat = report_path.stat()
    original = report_path.read_text(encoding="utf-8")
    assert '"filesScanned": 3' in original
    # 同长度替换一个数字，再恢复 mtime：size/mtime 不变，内容摘要变了
    report_path.write_text(
        original.replace('"filesScanned": 3', '"filesScanned": 4', 1),
        encoding="utf-8",
    )
    os.utime(report_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    detail = _error(_apply(client, preview), 409, "report_changed")
    assert detail["current"]["size"] == stat.st_size
    assert detail["current"]["sha256"] != preview["planToken"]["report"]["sha256"]
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_report_rewritten_as_invalid_json(client, report_path, tmp_path):
    """预览后报告被写成非法 JSON：保留 report_invalid（不是笼统的 report_changed）。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    report_path.write_text("{broken", encoding="utf-8")

    detail = _error(_apply(client, preview), 422, "report_invalid")
    assert "JSON" in detail["message"]
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_corrupted_ignore_list(client, report_path, tmp_path):
    """预览后忽略清单损坏：无法确认用户最新的排除决定，必须 fail-closed。

    已由既有用例覆盖「忽略清单内容变化 → plan_changed」；这里走读不出来的
    分支，错误码是 config_invalid 而计划仍未被消耗。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    ignore_path: Path = client.app.state.ignore_path
    ignore_path.write_text("{broken", encoding="utf-8")

    detail = _error(_apply(client, preview), 422, "config_invalid")
    assert "忽略清单" in detail["message"]
    assert client.app.state.plans.get(preview["planId"]) is not None, "校验失败不得消耗计划"
    assert not (tmp_path / "trash").exists()


def test_apply_reports_all_skipped_when_keeper_deleted(client, report_path, tmp_path):
    """预览后 keeper 被删除：执行端不能移动任何副本，任务要说明「一个都没动」。

    按实现，keeper 消失会让每个待移动文件的内容复核失败（无法读取保留项），
    因此结果是任务 succeeded + movedFiles=0 + skippedFiles=2，而不是 4xx。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    keeper, removals = _keeper_and_removals(preview)
    keeper.unlink()

    response = _apply(client, preview)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["movedFiles"] == 0
    assert task["skippedFiles"] == len(removals)
    assert task["message"] and "没有移动任何文件" in task["message"]
    assert all(path.exists() for path in removals), "复核失败的副本不能被移动"


def test_apply_reports_all_skipped_when_keeper_content_changed(client, report_path, tmp_path):
    """预览后 keeper 内容被改（同大小、mtime 复原）：采样复核失败，整组跳过。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    keeper, removals = _keeper_and_removals(preview)
    stat = keeper.stat()
    keeper.write_bytes(b"y" * SIZE)
    os.utime(keeper, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    response = _apply(client, preview)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["movedFiles"] == 0
    assert task["skippedFiles"] == len(removals)
    assert task["message"] and "没有移动任何文件" in task["message"]
    assert all(path.exists() for path in removals)


def test_apply_rejects_plan_evicted_by_new_previews(client, report_path, tmp_path):
    """预置计划容量上限：新预览挤掉最旧的一份，旧 planId 只能重新预览。"""
    first = _preview(client, report_path, tmp_path / "trash")
    for _ in range(GATE_MAX_PLANS):
        assert _preview(client, report_path, tmp_path / "trash")["planId"]
    assert len(client.app.state.plans) == GATE_MAX_PLANS

    response = _apply(client, first)
    _error(response, 409, "preview_required")
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_protection_policy_change(client, report_path, tmp_path):
    """预览后保护策略变化：令牌绑定的保护版本不再一致，必须重新预览。

    否则用户刚加进软保护的目录，会被预览时冻结的旧计划无视。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    client.app.state.manager.config.protect_soft.append(str(tmp_path / "sensitive"))

    detail = _error(_apply(client, preview), 409, "plan_changed")
    assert "保护策略" in detail["message"]
    assert not (tmp_path / "trash").exists()


def test_apply_rejects_token_with_tampered_report_fingerprint(client, report_path, tmp_path):
    """令牌被改 report 指纹但摘要自洽：服务端比的是「预览时保存的那份」而非摘要。

    篡改者可以公开重算 digest，所以仅比对 ``token.digest`` 不够；这里换掉
    report.size 后重新签名，必须命中 ``_payload_matches`` 的 plan_changed。
    """
    preview = _preview(client, report_path, tmp_path / "trash")
    original = PlanToken.from_dict(preview["planToken"])
    tampered_report = ReportFingerprint(
        path=original.report.path,
        size=original.report.size + 1,
        mtime_ns=original.report.mtime_ns,
        scan_started_at=original.report.scan_started_at,
        sha256=original.report.sha256,
    )
    rebuilt = PlanToken.create(
        report=tampered_report,
        protection=original.protection,
        policy=original.policy,
        items=original.items,
        groups=original.groups,
        previewed_at=original.previewed_at,
    )

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": rebuilt.to_dict(), "confirm": True},
    )
    detail = _error(response, 409, "plan_changed")
    assert "预览时保存的不一致" in detail["message"]
    assert not (tmp_path / "trash").exists()


def test_apply_requires_confirm_for_hundred_groups(client, tmp_path):
    """恰好 100 组触发组数确认阈值（与文件数阈值分开）；缺 confirm 不消耗计划。"""
    root = tmp_path / "hundred"
    root.mkdir()
    groups = []
    for index in range(100):
        groups.append(
            [write_file(root / f"h{index}-a.bin"), write_file(root / f"h{index}-b.bin")]
        )
    report = write_report(tmp_path, groups, name="hundred.json")

    preview = _preview(client, report, tmp_path / "trash")
    assert preview["groupCount"] == 100
    assert preview["requiresConfirmation"] is True

    response = _apply(client, preview, confirm=False)
    detail = _error(response, 409, "preview_required")
    assert detail["current"] == {"confirmRequired": True}
    assert client.app.state.plans.get(preview["planId"]) is not None, "缺 confirm 不得消耗计划"
    assert not (tmp_path / "trash").exists()


def test_apply_moves_readonly_removal(client, report_path, tmp_path):
    """只读属性不应阻止同卷移动，更不能让整批处置崩溃。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    keeper, removals = _keeper_and_removals(preview)
    for path in removals:
        os.chmod(path, 0o444)
    trash = tmp_path / "trash"
    try:
        response = _apply(client, preview)
        assert response.status_code == 200, response.text
        task = _wait(client, response.json()["id"])
        assert task["state"] == "succeeded", task
        assert task["movedFiles"] == len(removals)
        assert task["failedFiles"] == 0
        assert keeper.exists(), "保留项不能被移动"
        assert all(not path.exists() for path in removals)
    finally:
        # 只读属性随文件进入隔离区；清掉它，避免临时目录清理失败
        candidates = list(removals)
        if trash.exists():
            candidates.extend(trash.rglob("*"))
        for path in candidates:
            try:
                if path.is_file():
                    os.chmod(path, 0o666)
            except OSError:
                pass


def test_apply_reports_failed_when_removal_is_locked(client, report_path, tmp_path):
    """待移动文件被其他句柄占用：该文件记为失败，其余照常移动，任务状态 failed。"""
    preview = _preview(client, report_path, tmp_path / "trash")
    keeper, removals = _keeper_and_removals(preview)
    assert len(removals) == 2
    handle = open(removals[0], "rb")
    try:
        response = _apply(client, preview)
        assert response.status_code == 200, response.text
        task = _wait(client, response.json()["id"])
        assert task["state"] == "failed", task
        assert task["failedFiles"] == 1
        assert task["movedFiles"] == 1, "其余可移动文件应继续处理"
        assert task["error"] and "移动失败" in task["error"]
        assert removals[0].exists(), "被占用的文件不能被移走"
        assert not removals[1].exists()
        assert keeper.exists()
    finally:
        handle.close()


def test_apply_refuses_trash_that_contains_report_file(client, tmp_path, data):
    """报告本身放在隔离区目录里：预览可以看，但执行必须拒绝把资料目录当隔离区。"""
    trash = tmp_path / "trash"
    trash.mkdir()
    report = write_report(
        trash,
        [
            [
                data / "docs" / "报告.pdf",
                data / "docs" / "报告 - 副本.pdf",
                data / "docs" / "报告 - 副本(2).pdf",
            ]
        ],
        name="report.json",
    )
    preview = _preview(client, report, trash)
    response = _apply(client, preview)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "failed", task
    assert task["error"] and "拒绝作为隔离区使用" in task["error"]
    assert task["movedFiles"] == 0
    assert (data / "docs" / "报告 - 副本.pdf").exists(), "拒绝时必须保持磁盘零变化"


def test_apply_invalid_drive_trash_should_report_trash_invalid(tmp_path, data):
    """隔离区盘符无效（盘符不存在）：应报 422 trash_invalid，而不是 500。

    回归用例：``TrashLock.probe_busy`` 在锁文件不存在时直接返回 False，
    随后 ``start_apply`` 的 ``TrashLock.acquire`` 抛 OSError。修复前
    ``apply_start`` 只捕获 TrashBusy，OSError 穿透成 500；现在统一转成
    trash_invalid 并把计划放回，用户换一个隔离区即可重试。
    """
    from fastapi.testclient import TestClient

    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    trash = _nonexistent_drive() + "\\dupfind-negative-apply-trash"
    report = write_report(
        tmp_path,
        [
            [
                data / "docs" / "报告.pdf",
                data / "docs" / "报告 - 副本.pdf",
                data / "docs" / "报告 - 副本(2).pdf",
            ]
        ],
        name="invalid-trash.json",
    )
    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "ignore.json",
    )
    with TestClient(
        app,
        base_url=WEB_BASE_URL,
        headers=WEB_CLIENT_HEADERS,
        raise_server_exceptions=False,
    ) as client:
        preview_response = client.post(
            "/api/apply/preview", json={"reportPath": str(report), "trash": trash}
        )
        assert preview_response.status_code == 200, preview_response.text
        preview = preview_response.json()
        response = client.post(
            "/api/apply",
            json={
                "planId": preview["planId"],
                "planToken": preview["planToken"],
                "confirm": True,
            },
        )
        assert response.status_code == 422, (
            f"预期 trash_invalid 422，实际 {response.status_code}：{response.text}"
        )
        detail = response.json()["detail"]
        assert detail["code"] == "trash_invalid"
        assert (data / "docs" / "报告 - 副本.pdf").exists()
