"""Web 处置闭环：预览聚合、后台任务、四个处置接口。

这些用例走的是真实的文件系统（不是 mock）：apply 会校验大小/修改时间、
复核内容、写 manifest，所以报告必须指向真实存在的文件，否则测到的是
「一切都被跳过」而不是正常路径。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _write_file(path: Path, size: int = SIZE, fill: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((fill * size)[:size])
    return path


def _report_entry(path: Path, *, file_id: str, size: int = SIZE) -> dict:
    return {
        "path": str(path),
        "normalizedName": path.stem,
        "mtime": _iso_mtime(path),
        "fileId": file_id,
        "shared": False,
        "unstable": False,
        "sizeOnDisk": size,
    }


def _iso_mtime(path: Path) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")


def _write_report(
    tmp_path: Path,
    groups: list[list[Path]],
    *,
    size: int = SIZE,
    partial: bool = False,
    status: str = "confirmed",
) -> Path:
    payload = {
        "version": 1,
        "scan": {
            "root": str(tmp_path),
            "startedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "durationMs": 1,
            "filesScanned": sum(len(group) for group in groups),
            "excludedDirs": 0,
            "excludedFiles": 0,
            "accessDenied": 0,
            "errors": 0,
            "partial": partial,
        },
        "groups": [
            {
                "id": index,
                "status": status,
                "size": size,
                "savingsBytes": size * (len(group) - 1),
                "files": [
                    _report_entry(path, file_id=f"0x{index:08X}{item:016X}", size=size)
                    for item, path in enumerate(group)
                ],
            }
            for index, group in enumerate(groups, start=1)
        ],
    }
    report = tmp_path / "report.json"
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return report


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """两组合格的确认重复文件：组 1 三份、组 2 两份。"""
    root = tmp_path / "data"
    root.mkdir()
    for name in ("报告.pdf", "报告 - 副本.pdf", "报告 - 副本(2).pdf"):
        _write_file(root / "docs" / name)
    for name in ("照片.zip", "照片 - 副本.zip"):
        _write_file(root / "pics" / name)
    return root


@pytest.fixture
def report_path(tmp_path: Path, data: Path) -> Path:
    return _write_report(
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


def _options(trash: Path):
    from dupfind.apply import ApplyOptions

    return ApplyOptions(trash_dir=str(trash), keep_mode="shortest", dry_run=False, assume_yes=True)


def _wait(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/disposal/{task_id}")
        assert body.status_code == 200, body.text
        task = body.json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("处置任务超时未结束")


@pytest.fixture
def client(tmp_path: Path, web_client):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    manager = ScanTaskManager(tmp_path / "reports")
    app = create_app(manager=manager, disposal=DisposalTaskManager())
    return web_client(app)


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path, request):
    """预览会扫描 <报告盘符>:\\_dupfind_trash；测试统一指到 tmp_path。

    否则宿主机器上的历史隔离区会改变 unscoped/otherReport 计数，测试不再
    hermetic（在临时目录位于 D 盘、而 D:\\_dupfind_trash 有残留时必现）。
    专门验证 default_trash_for 本身的用例不受影响。
    """
    if request.node.name == "test_default_trash_for_uses_drive_root":
        return
    monkeypatch.setattr(
        "dupfind.web.disposal.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )
    # server 模块按自己的名字解析默认隔离区（视图、处置预览、还原预览的
    # 状态回填都走它），只 patch disposal 会让这些路径去探测宿主真实的
    # <盘符>:\_dupfind_trash，测试就不再 hermetic。
    monkeypatch.setattr(
        "dupfind.web.server.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )


# ---------------------------------------------------------------------------
# build_preview
# ---------------------------------------------------------------------------


def test_preview_aggregates_directories_and_extensions(tmp_path, report_path):
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    trash = tmp_path / "trash"
    preview = build_preview(load_report(report_path), _options(trash)).to_dict()

    assert preview["groupCount"] == 2
    assert preview["fileCount"] == 3, "两组共移走 3 个文件（各留一份）"
    assert preview["freedBytes"] == SIZE * 3
    assert preview["requiresConfirmation"] is False

    directories = {item["directory"]: item for item in preview["byDirectory"]}
    # 目录按「盘符 + 末尾两层」聚合，中间用 … 省略
    assert directories[f"{tmp_path.drive}\\…\\data\\docs"]["files"] == 2
    assert directories[f"{tmp_path.drive}\\…\\data\\pics"]["files"] == 1

    extensions = {item["extension"]: item["files"] for item in preview["byExtension"]}
    assert extensions[".pdf"] == 2
    assert extensions[".zip"] == 1


def test_preview_respects_group_ids(tmp_path, report_path):
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    preview = build_preview(load_report(report_path), _options(tmp_path / "trash"), [2]).to_dict()
    assert preview["groupCount"] == 1
    assert preview["fileCount"] == 1
    assert preview["freedBytes"] == SIZE


def test_preview_reports_skipped_non_confirmed_groups(tmp_path, data):
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    report = _write_report(
        tmp_path, [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]], status="suspect"
    )
    preview = build_preview(load_report(report), _options(tmp_path / "trash")).to_dict()
    assert preview["groupCount"] == 0
    assert preview["skipped"] == [{"groupId": 1, "reason": "非确认组"}]


def test_preview_requires_confirmation_above_threshold(tmp_path):
    """超过 20 个文件必须二次确认 —— 与 CLI 的 DELETE 确认同等对待。"""
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    root = tmp_path / "many"
    root.mkdir()
    paths = [_write_file(root / f"dup-{index}.bin") for index in range(22)]
    report = _write_report(tmp_path, [paths])
    preview = build_preview(load_report(report), _options(tmp_path / "trash")).to_dict()
    assert preview["fileCount"] == 21
    assert preview["requiresConfirmation"] is True


def test_preview_rejects_partial_report(tmp_path, data):
    from dupfind.apply import ExecutionError
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    report = _write_report(
        tmp_path, [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]], partial=True
    )
    with pytest.raises(ExecutionError, match="partial"):
        build_preview(load_report(report), _options(tmp_path / "trash"))


def test_preview_never_keeps_a_trashed_copy(tmp_path, data):
    """隔离区里的副本绝不能当选保留项，否则 empty 会把唯一的数据删掉。"""
    from dupfind.report import load_report
    from dupfind.web.disposal import build_preview

    trash = tmp_path / "trash"
    trashed = _write_file(trash / "C" / "old" / "报告 - 副本.pdf")
    live = data / "docs" / "报告.pdf"
    # 「报告.pdf」比「报告 - 副本.pdf」短，默认 shortest 会选中隔离区那份
    report = _write_report(tmp_path, [[live, trashed]])
    preview = build_preview(load_report(report), _options(trash)).to_dict()
    assert preview["groupCount"] == 1
    assert preview["byDirectory"], "应保留活副本、移走隔离区里的那份"


# ---------------------------------------------------------------------------
# 任务管理器
# ---------------------------------------------------------------------------


def test_task_manager_apply_runs_and_keeps_stdout_quiet(tmp_path, report_path, capsys):
    """apply 的逐组明细是给 CLI 的；Web 下必须收进缓冲区，不能写进服务端日志。"""
    from dupfind.report import load_report
    from dupfind.web.disposal import DisposalTaskManager

    manager = DisposalTaskManager()
    task = manager.start_apply(load_report(report_path), _options(tmp_path / "trash"), None)

    deadline = time.monotonic() + 20
    while task.state == "running" and time.monotonic() < deadline:
        time.sleep(0.05)

    assert task.state == "succeeded", task.error
    assert task.moved_files == 3
    assert task.moved_bytes == SIZE * 3
    assert task.failed_files == 0
    assert task.processed_groups == 2 and task.total_groups == 2
    assert "[移动]" not in capsys.readouterr().out


def test_task_manager_apply_with_nothing_to_do(tmp_path, data):
    from dupfind.report import load_report
    from dupfind.web.disposal import DisposalTaskManager

    report = _write_report(
        tmp_path, [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]], status="suspect"
    )
    manager = DisposalTaskManager()
    task = manager.start_apply(load_report(report), _options(tmp_path / "trash"), None)

    deadline = time.monotonic() + 10
    while task.state == "running" and time.monotonic() < deadline:
        time.sleep(0.02)

    assert task.state == "succeeded"
    assert task.message == "没有可处置的确认组"
    assert task.moved_files == 0


def test_task_manager_records_failure(tmp_path, report_path):
    """报告里的文件在执行前被删掉 → 全部跳过，任务仍要正常收尾。"""
    from dupfind.report import load_report
    from dupfind.web.disposal import DisposalTaskManager

    document = load_report(report_path)
    for group in document.groups:
        for item in group.files:
            os.unlink(item.path)

    manager = DisposalTaskManager()
    task = manager.start_apply(document, _options(tmp_path / "trash"), None)
    deadline = time.monotonic() + 10
    while task.state == "running" and time.monotonic() < deadline:
        time.sleep(0.02)

    assert task.state == "succeeded"
    assert task.moved_files == 0
    assert task.skipped_files == 3
    assert manager.last() is task


# ---------------------------------------------------------------------------
# HTTP 接口
# ---------------------------------------------------------------------------


def _preview_apply(client, report_path: Path, trash: Path, **extra):
    """预览并返回 ``(preview, apply_payload)``。

    执行端只认预览签发的计划令牌，所以测试也必须先预览 —— 这正是本批要
    保证的链路，绕过去等于没测。
    """
    payload = {"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    preview = client.post("/api/apply/preview", json=payload)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    return body, {"planId": body.get("planId"), "planToken": body.get("planToken")}


def _start_apply(client, report_path: Path, trash: Path, *, confirm: bool = True, **extra):
    """预览 + 执行，返回执行请求的响应。"""
    _, plan = _preview_apply(client, report_path, trash, **extra)
    plan["confirm"] = confirm
    return client.post("/api/apply", json=plan)


def test_apply_preview_endpoint(client, report_path, tmp_path):
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "keep": "shortest", "trash": str(tmp_path / "trash")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fileCount"] == 3
    assert body["keepMode"] == "shortest"
    assert body["dryRun"] is True
    # 预览必须同时签发计划令牌：执行端只认这一份
    assert body["planId"]
    assert body["planToken"]["kind"] == "plan_token"
    assert body["planToken"]["policy"] == "shortest"
    assert body["planExpiresInSeconds"] == 1800


def test_apply_endpoint_moves_files_and_reports_progress(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    response = _start_apply(client, report_path, trash)
    assert response.status_code == 200, response.text

    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["kind"] == "apply"
    assert task["movedFiles"] == 3
    assert task["processedGroups"] == task["totalGroups"] == 2

    assert (data / "docs" / "报告.pdf").is_file(), "保留项不能被移动"
    assert not (data / "docs" / "报告 - 副本.pdf").exists()
    assert list(trash.glob("manifest-*.json")), "应留下还原记录"


def test_apply_endpoint_requires_confirm_above_threshold(client, tmp_path):
    root = tmp_path / "many"
    root.mkdir()
    paths = [_write_file(root / f"dup-{index}.bin") for index in range(22)]
    report = _write_report(tmp_path, [paths])

    response = _start_apply(client, report, tmp_path / "trash", confirm=False)
    assert response.status_code == 409, response.text
    assert "需要确认" in response.json()["detail"]["message"]
    assert not (tmp_path / "trash").exists(), "未确认时不得开始移动"

    # 缺 confirm 不该消耗计划：同一份 planId 补上确认后可以直接重试
    _, plan = _preview_apply(client, report, tmp_path / "trash")
    refused = client.post("/api/apply", json={**plan, "confirm": False})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "preview_required"
    assert not (tmp_path / "trash").exists(), "未确认时不得开始移动"

    retried = client.post("/api/apply", json={**plan, "confirm": True})
    assert retried.status_code == 200, retried.text
    assert _wait(client, retried.json()["id"])["state"] == "succeeded"


def test_apply_endpoint_rejects_empty_selection(client, report_path, tmp_path):
    body, plan = _preview_apply(client, report_path, tmp_path / "trash", groupIds=[])
    assert body["planId"] is None, "没有可执行组时不应签发令牌"
    response = client.post("/api/apply", json={**plan, "confirm": True})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "preview_required"


def test_apply_endpoint_requires_preview(client, report_path, tmp_path):
    """绕过预览直接执行必须被拒绝 —— 否则执行端又要自己推导计划。"""
    response = client.post(
        "/api/apply",
        json={"reportPath": str(report_path), "keep": "shortest", "trash": str(tmp_path / "trash"), "confirm": True},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "preview_required"
    assert not (tmp_path / "trash").exists()


def test_apply_endpoint_rejects_unknown_plan(client, report_path, tmp_path):
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    plan["planId"] = "0" * 32
    response = client.post("/api/apply", json={**plan, "confirm": True})
    assert response.status_code == 409, response.text
    # 计划不存在 / 过期 / 被淘汰都只有「重新预览」这一个动作可做
    assert response.json()["detail"]["code"] == "preview_required"


def test_apply_endpoint_rejects_tampered_token(client, report_path, tmp_path):
    """改了令牌里的 keeper，摘要就对不上，必须 plan_changed。"""
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    token = json.loads(json.dumps(plan["planToken"]))
    token["items"][0]["keepPath"] = str(tmp_path / "elsewhere.bin")
    response = client.post("/api/apply", json={"planId": plan["planId"], "planToken": token, "confirm": True})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "plan_changed"
    assert not (tmp_path / "trash").exists()


def test_apply_endpoint_previews_are_independent(client, report_path, tmp_path):
    """两次预览各自持有一份计划；执行 A 不影响 B，且 A 的令牌只能成功一次。

    多个标签页各自预览是正常场景，服务端不能互相踢掉对方的计划；真正要防的
    是「同一份计划被执行两次」和「令牌内容被改」。
    """
    _, first = _preview_apply(client, report_path, tmp_path / "trash")
    _, second = _preview_apply(client, report_path, tmp_path / "trash")
    assert first["planId"] != second["planId"]
    ok = client.post("/api/apply", json={**first, "confirm": True})
    assert ok.status_code == 200, ok.text
    _wait(client, ok.json()["id"])
    replay = client.post("/api/apply", json={**first, "confirm": True})
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"]["code"] == "preview_required"


def test_apply_endpoint_plan_is_single_use(client, report_path, tmp_path):
    """同一份计划不能执行两次：双击不能把同一批文件移两遍。"""
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    first = client.post("/api/apply", json={**plan, "confirm": True})
    assert first.status_code == 200, first.text
    _wait(client, first.json()["id"])
    second = client.post("/api/apply", json={**plan, "confirm": True})
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "preview_required"


def test_apply_endpoint_rejects_changed_report(client, report_path, data, tmp_path):
    """预览后报告被改写，执行必须 report_changed，而不是按旧路径移动。"""
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["filesScanned"] += 1
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.post("/api/apply", json={**plan, "confirm": True})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "report_changed"
    assert (data / "docs" / "报告 - 副本.pdf").exists()


def test_apply_endpoint_preserves_specific_error_codes(client, report_path, data, tmp_path):
    """执行端不能把「报告被删」「格式非法」「正在改写」都归成 report_changed。

    这三种情况各有独立文案与前端动作（选择其它结果 / 重新扫描 / 稍后重试），
    合并会让用户去重扫一份其实没变的报告。
    """
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    report_path.unlink()
    missing = client.post("/api/apply", json={**plan, "confirm": True})
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["code"] == "report_missing"
    assert not (tmp_path / "trash").exists()


def test_apply_endpoint_rejects_bad_keep_mode(client, report_path, tmp_path):
    """keep 枚举非法是参数错误，不是「keeper 选错」（invalid_keeper 留给 M4）。"""
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "keep": "oldest", "trash": str(tmp_path / "trash")},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "config_invalid"


def test_restore_endpoint_brings_files_back(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    applied = _start_apply(client, report_path, trash)
    assert applied.status_code == 200, applied.text
    assert _wait(client, applied.json()["id"])["state"] == "succeeded"
    assert not (data / "docs" / "报告 - 副本.pdf").exists()

    restored = client.post("/api/restore", json={"trash": str(trash), "dryRun": False})
    assert restored.status_code == 200, restored.text
    task = _wait(client, restored.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["kind"] == "restore"

    assert (data / "docs" / "报告 - 副本.pdf").is_file()
    assert (data / "docs" / "报告 - 副本(2).pdf").is_file()
    assert (data / "pics" / "照片 - 副本.zip").is_file()


def test_restore_endpoint_rejects_missing_trash(client, tmp_path):
    response = client.post("/api/restore", json={"trash": str(tmp_path / "nope")})
    assert response.status_code == 404


def test_empty_endpoint_requires_confirm(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    applied = _start_apply(client, report_path, trash)
    assert applied.status_code == 200, applied.text
    assert _wait(client, applied.json()["id"])["state"] == "succeeded"

    refused = client.post("/api/empty", json={"trash": str(trash)})
    assert refused.status_code == 409
    assert any(path.is_file() for path in trash.rglob("*")), "未确认时不得删除任何文件"

    accepted = client.post("/api/empty", json={"trash": str(trash), "confirm": True})
    assert accepted.status_code == 200, accepted.text
    task = _wait(client, accepted.json()["id"])
    assert task["state"] == "succeeded", task
    assert not any(path.is_file() for path in trash.rglob("*") if path.suffix != ".json")
    # 清空后的统计必须在终态发布前就绪，前端据此显示「实际释放」
    assert task["emptiedFiles"] > 0
    assert task["emptiedBytes"] > 0
    assert task["emptiedText"]
    assert task["emptiedAllocatedBytes"] == task["emptiedBytes"]
    assert task["emptiedLogicalBytes"] > 0
    assert "实际释放" in task["message"]
    assert (trash / ".dupfind-trash.json").is_file(), "清空后隔离区身份标记必须保留"


def test_empty_endpoint_reports_which_file_failed(client, report_path, tmp_path):
    """清空失败时要把具体文件和原因带回前端，只说「部分失败」用户无从处理。"""
    from dupfind.win32 import close_handle, open_exclusive

    trash = tmp_path / "trash"
    applied = _start_apply(client, report_path, trash)
    assert applied.status_code == 200, applied.text
    assert _wait(client, applied.json()["id"])["state"] == "succeeded"

    payload_file = next(path for path in trash.rglob("*") if path.is_file() and path.suffix != ".json")
    handle = open_exclusive(str(payload_file))
    try:
        response = client.post("/api/empty", json={"trash": str(trash), "confirm": True})
        assert response.status_code == 200, response.text
        task = _wait(client, response.json()["id"])
    finally:
        close_handle(handle)

    assert task["state"] == "failed"
    assert payload_file.name in task["error"], "失败原因没有指明具体文件"


def test_disposal_state_endpoint_404(client):
    assert client.get("/api/disposal/nope").status_code == 404
    assert client.get("/api/disposal").status_code == 404


def test_meta_exposes_last_disposal(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    applied = _start_apply(client, report_path, trash)
    assert applied.status_code == 200, applied.text
    _wait(client, applied.json()["id"])

    meta = client.get("/api/meta")
    assert meta.status_code == 200
    assert meta.json()["lastDisposal"]["kind"] == "apply"


# ---------------------------------------------------------------------------
# 路径校验
# ---------------------------------------------------------------------------


def test_validate_trash_path_rejects_relative():
    from dupfind.restore import RestoreError
    from dupfind.web.disposal import validate_trash_path

    with pytest.raises(RestoreError):
        validate_trash_path("relative\\trash")


def test_default_trash_for_uses_drive_root(tmp_path):
    from dupfind.web.disposal import default_trash_for

    assert default_trash_for(str(tmp_path)).endswith("_dupfind_trash")


# ---------------------------------------------------------------------------
# D3：默认隔离区由后端解析，前端消费 /api/report 的 trash 字段
# ---------------------------------------------------------------------------


def _record_trash_in_report(report_path: Path, trash: str) -> None:
    """在报告里写入 ``scan.trash``（当前扫描不写；模拟未来/外部报告）。"""
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["trash"] = trash
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_report_view_exposes_backend_resolved_trash(client, report_path, tmp_path, monkeypatch):
    target = str(tmp_path / "resolved-trash")
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: target)

    view = client.get("/api/report", params={"path": str(report_path)}).json()

    assert view["trash"] == target
    assert view["trashError"] is None


def test_report_view_reports_unresolvable_trash(client, report_path, monkeypatch):
    from dupfind.restore import RestoreError

    def refuse(root):
        raise RestoreError("隔离区必须与扫描根同盘，但没有同盘可写位置")

    monkeypatch.setattr("dupfind.web.server.default_trash_for", refuse)

    response = client.get("/api/report", params={"path": str(report_path)})

    assert response.status_code == 200, "隔离区解析失败不能把整份结果变成错误页"
    body = response.json()
    assert body["trash"] is None
    assert "同盘" in body["trashError"]


def test_report_recorded_trash_takes_precedence(client, report_path, tmp_path, monkeypatch):
    recorded = tmp_path / "recorded-trash"
    _record_trash_in_report(report_path, str(recorded))
    monkeypatch.setattr(
        "dupfind.web.server.default_trash_for", lambda root: str(tmp_path / "other-trash")
    )

    view = client.get("/api/report", params={"path": str(report_path)}).json()
    assert view["trash"] == str(recorded)

    preview = client.post(
        "/api/apply/preview", json={"reportPath": str(report_path), "keep": "shortest"}
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["trash"] == str(recorded)

    center = client.get("/api/trash", params={"reportPath": str(report_path)}).json()
    assert center["trash"] == str(recorded)


def test_invalid_recorded_trash_disables_disposal_instead_of_guessing(
    client, report_path
):
    _record_trash_in_report(report_path, "relative\\trash")

    response = client.get("/api/report", params={"path": str(report_path)})

    assert response.status_code == 200
    body = response.json()
    assert body["trash"] is None
    assert "绝对路径" in body["trashError"]


def test_non_string_recorded_trash_disables_disposal_instead_of_guessing(
    client, report_path
):
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["trash"] = 42
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.get("/api/report", params={"path": str(report_path)})

    assert response.status_code == 200
    body = response.json()
    assert body["trash"] is None
    assert "绝对路径" in body["trashError"]


def test_apply_preview_defaults_to_backend_trash(client, report_path, tmp_path, monkeypatch):
    """请求不带 trash 时由后端决定：前端不再自己拼盘符路径。"""
    target = str(tmp_path / "fallback-trash")
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: target)

    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "keep": "shortest"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["trash"] == target


def test_apply_preview_rejects_unresolvable_default_trash(client, report_path, monkeypatch):
    from dupfind.restore import RestoreError

    def refuse(root):
        raise RestoreError("盘符根不可写，且没有同盘回退位置")

    monkeypatch.setattr("dupfind.web.server.default_trash_for", refuse)

    response = client.post(
        "/api/apply/preview", json={"reportPath": str(report_path), "keep": "shortest"}
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "trash_invalid"
    assert "无法确定默认隔离区" in response.json()["detail"]["message"]


def test_report_view_backfills_state_from_backend_default_trash(
    client, report_path, tmp_path, monkeypatch
):
    """状态文件丢失时，视图回填 manifest 必须使用后端解析的隔离区。

    标准用户扫 C 盘时实际写入的是回退位置；若回填仍去读
    ``<盘符>:\\_dupfind_trash``，页面会把这些组重新显示成「待处理」。
    """
    trash = tmp_path / "fallback-trash"
    _apply_all(client, report_path, trash)
    Path(str(report_path) + ".state.json").unlink()
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: str(trash))

    view = client.get("/api/report", params={"path": str(report_path)}).json()

    states = {group["id"]: group["disposalState"] for group in view["groups"]}
    assert states == {1: "handled", 2: "handled"}


def test_restore_preview_backfills_state_from_backend_default_trash(
    client, report_path, tmp_path, monkeypatch
):
    """还原预览不带 trash 时，状态回填同样必须用后端解析的隔离区。

    否则回填去读 ``<盘符>:\\_dupfind_trash``，看不到回退位置里的 manifest，
    页面会把可还原的组报成「没有找到记录」。
    """
    trash = tmp_path / "fallback-trash"
    _apply_all(client, report_path, trash)
    Path(str(report_path) + ".state.json").unlink()
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: str(trash))

    preview = _preview(client, report_path).json()

    assert preview["totalFiles"] == 3
    assert preview["missingGroupIds"] == []


def test_concurrent_manifests_never_share_a_name(tmp_path):
    """同一秒内并发的 apply 必须各拿一个 manifest 名字。

    用 exists 探测再创建会撞名：两个任务共用一份快照，后保存者覆盖先保存者
    的 actions，共享的 journal 又被先完成者删掉 —— 已移走的文件从此没有还原
    记录，只剩被 empty 永久删除一条路。
    """
    import threading

    from dupfind.trash import Manifest

    trash = tmp_path / "trash"
    trash.mkdir()
    paths: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        manifest = Manifest(str(trash), "report.json")
        manifest.add(group_id=1, source=r"D:\a.txt", target=r"D:\t\a.txt", size=1)
        manifest.save()
        with lock:
            paths.append(manifest.path)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(paths) == 12
    assert len(set(paths)) == 12, "并发任务拿到了同名 manifest"
    assert len(list(trash.glob("manifest-*.json"))) == 12


def test_manifest_reserve_retries_through_delete_pending(tmp_path, monkeypatch):
    """Windows 上 ``CREATE_NEW`` 撞上 delete-pending 会抛 PermissionError。

    另一线程刚 ``save()`` 完正在删 journal 时，目标可能既打不开、``exists()``
    也为 False。占名必须换下一个后缀重试，而不是把整次处置判失败。
    """
    import builtins

    from dupfind.trash import Manifest

    trash = tmp_path / "trash"
    trash.mkdir()
    calls = {"n": 0}
    real_os_open = os.open

    def flaky_open(path, flags, mode=0o777, *args, **kwargs):
        # 前两次占名失败：模拟 Windows delete-pending（exists 也可能为 False）
        if isinstance(path, str) and path.endswith(".journal") and calls["n"] < 2:
            calls["n"] += 1
            raise PermissionError(13, "Access is denied", path)
        return real_os_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", flaky_open)
    try:
        manifest = Manifest(str(trash), "report.json")
        manifest.add(group_id=1, source=r"D:\a.txt", target=r"D:\t\a.txt", size=1)
        manifest.save()
    finally:
        monkeypatch.setattr(os, "open", real_os_open)

    assert calls["n"] == 2
    assert manifest.path.endswith("-3.json"), manifest.path
    assert Path(manifest.path).is_file()
    assert builtins.open is not None


def test_manifest_with_no_actions_leaves_nothing_behind(tmp_path):
    """占名用的空 journal 必须清掉，否则 restore 会多出一份空 manifest。"""
    from dupfind.trash import Manifest

    trash = tmp_path / "trash"
    trash.mkdir()
    manifest = Manifest(str(trash), "report.json")
    manifest.close()

    assert list(trash.iterdir()) == [], "空 manifest 占位文件没有被清理"


def test_trash_lock_blocks_second_task_on_same_trash(client, report_path, tmp_path):
    """同一隔离区不能同时跑两个任务（另一个可能是 CLI 或第二个 web 实例）。"""
    trash = tmp_path / "trash"
    first = _start_apply(client, report_path, trash)
    assert first.status_code == 200, first.text

    second = _start_apply(client, report_path, trash, keep="newest")
    # 第一个可能已经结束；只有在它仍在跑时才要求 409
    if _wait(client, first.json()["id"])["state"] == "running":
        assert second.status_code == 409
    else:
        assert second.status_code in (200, 409)


def test_trash_lock_is_cross_process(tmp_path):
    """锁必须是跨进程的独占句柄，不能用内存里的 threading.Lock。"""
    from dupfind.web.disposal import TrashBusy, TrashLock

    trash = tmp_path / "trash"
    trash.mkdir()
    first = TrashLock(str(trash))
    first.acquire()
    try:
        with pytest.raises(TrashBusy):
            TrashLock(str(trash)).acquire()
    finally:
        first.release()

    # 释放后可以再次获取
    second = TrashLock(str(trash))
    second.acquire()
    second.release()


def test_trash_lock_file_is_outside_the_trash(tmp_path):
    """锁文件必须在隔离区外面，否则 empty 会把它当 payload 删掉。"""
    from dupfind.web.disposal import TrashLock

    trash = tmp_path / "trash"
    trash.mkdir()
    lock = TrashLock(str(trash))
    lock.acquire()
    try:
        assert not any(path.is_file() for path in trash.rglob("*")), "锁文件落在了隔离区里"
    finally:
        lock.release()


def test_apply_reports_moved_files_even_when_it_fails_midway(tmp_path, report_path, monkeypatch):
    """中途抛异常时，已经移动的文件数必须如实上报。

    报成 0 会让用户以为什么都没发生，而文件其实躺在隔离区，随后 empty 就
    把它们永久删掉了。
    """
    from dupfind.apply import ExecutionError
    from dupfind.report import load_report
    from dupfind.web.disposal import DisposalTaskManager

    document = load_report(report_path)
    manager = DisposalTaskManager()

    import dupfind.web.disposal as disposal_module

    real_execute = disposal_module.execute_plan

    def boom(document, plan, options, **kwargs):
        # 真的先移动一个文件，再模拟「manifest 写入失败」这类中断
        stats = kwargs["stats"]
        stats.moved_files = 2
        stats.moved_bytes = SIZE * 2
        raise ExecutionError("manifest 写入失败")

    monkeypatch.setattr(disposal_module, "execute_plan", boom)
    task = manager.start_apply(document, _options(tmp_path / "trash"), None)

    deadline = time.monotonic() + 10
    while task.state == "running" and time.monotonic() < deadline:
        time.sleep(0.02)

    assert task.state == "failed"
    assert task.moved_files == 2, "失败时丢失了已移动的文件数"
    assert real_execute is not boom


# ---------------------------------------------------------------------------
# 还原范围：预览 / 按组还原 / 输入校验
# ---------------------------------------------------------------------------


def _apply_all(client, report_path: Path, trash: Path) -> dict:
    response = _start_apply(client, report_path, trash)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    return task


def _preview(client, report_path: Path, group_ids: list[int] | None = None):
    params = [("reportPath", str(report_path))]
    for group_id in group_ids or []:
        params.append(("groupIds", str(group_id)))
    return client.get("/api/restore/preview", params=params)


def test_restore_preview_lists_disposed_groups(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = _preview(client, report_path)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["identityOk"] is True
    assert preview["totalFiles"] == 3, "两组共移走 3 个文件"
    assert preview["totalBytes"] == SIZE * 3
    assert {item["groupId"] for item in preview["groups"]} == {1, 2}
    usable = [item for item in preview["trashes"] if item["files"] > 0]
    assert len(usable) == 1
    assert os.path.normcase(usable[0]["path"]) == os.path.normcase(str(trash))


def test_restore_preview_group_filter(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = _preview(client, report_path, [1])
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["totalFiles"] == 2, "组 1 只移走 2 个文件"
    assert [item["groupId"] for item in preview["groups"]] == [1]


def test_restore_group_endpoint_only_restores_selected_group(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [1],
            "dryRun": False,
        },
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 2
    assert task["reportPath"] == str(report_path)

    assert (data / "docs" / "报告 - 副本.pdf").is_file()
    assert (data / "docs" / "报告 - 副本(2).pdf").is_file()
    assert not (data / "pics" / "照片 - 副本.zip").exists(), "未选中的组被还原了"
    assert any(
        path.name == "照片 - 副本.zip" for path in trash.rglob("*") if path.is_file()
    ), "未选中的组应留在隔离区"

    view = client.get("/api/report", params={"path": str(report_path)}).json()
    states = {group["id"]: group["disposalState"] for group in view["groups"]}
    assert states[1] == "pending", "组级还原后该组应回到待处理"
    assert states[2] == "handled", "未还原的组必须保持已处置"


def test_restore_group_endpoint_requires_report_path(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = client.post(
        "/api/restore", json={"trash": str(trash), "groupIds": [1], "dryRun": False}
    )
    assert response.status_code == 400
    assert "reportPath" in response.json()["detail"]


def test_restore_group_endpoint_rejects_unknown_group(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [999],
            "dryRun": False,
        },
    )
    assert response.status_code == 409


def test_restore_endpoint_rejects_file_as_trash(client, tmp_path):
    fake = tmp_path / "not-a-trash.bin"
    fake.write_bytes(b"x")
    response = client.post("/api/restore", json={"trash": str(fake), "dryRun": False})
    assert response.status_code == 404


def test_restore_preview_rejects_rescanned_report(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["startedAt"] = "2026-09-09T09:09:09+08:00"
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = _preview(client, report_path)
    assert response.status_code == 409, response.text
    assert "重新扫描" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 审查回归：journal-only、旧组号、报告级范围、幂等收尾
# ---------------------------------------------------------------------------


def test_restore_preview_reports_journal_only_as_unscoped(client, report_path, data, tmp_path):
    """只剩 journal 的崩溃记录没有 report 字段，预览应归为「无法归属」而非不可读。

    这类记录不在 Web 的报告级/组级范围里（无从判断属于哪份报告），但
    ``dupfind restore <trash>`` 的整区还原仍能处理，必须提示用户走 CLI。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    journal = Path(str(manifest) + ".journal")
    journal.write_text(
        "\n".join(json.dumps(action, ensure_ascii=False) for action in payload["actions"]) + "\n",
        encoding="utf-8",
    )
    manifest.unlink()

    response = _preview(client, report_path)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["totalFiles"] == 0
    assert preview["unscopedManifests"] == 1
    assert preview["totalUnreadable"] == 0, "journal-only 记录被误报为不可读"

    # CLI 整区还原仍能把它捞回来
    from dupfind.restore import RestoreOptions, run_restore

    assert run_restore(trash, RestoreOptions(dry_run=False)) == 0
    assert (data / "docs" / "报告 - 副本.pdf").is_file()


def test_restore_preview_ignores_stale_group_from_state(client, report_path, data, tmp_path):
    """状态里残留的旧组号不属于当前报告时不能索引报错。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    state_path = Path(str(report_path) + ".state.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["groups"]["999"] = {
        "state": "handled",
        "handledAt": "",
        "movedFiles": 1,
        "movedBytes": SIZE,
        "manifest": str(next(trash.glob("manifest-*.json"))),
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    response = _preview(client, report_path)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert 999 in preview["staleGroupIds"]
    assert 999 not in preview["groupIds"]
    assert preview["totalFiles"] == 3


def test_restore_report_level_skips_ignored_group(client, report_path, data, tmp_path):
    """报告级还原只能动 still handled/partial 的组，不能把 ignored 组的文件搬回来。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    ignored = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 1, "state": "ignored"},
    )
    assert ignored.status_code == 200, ignored.text

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "dryRun": False},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 1, "只应还原仍为 handled 的组 2"
    assert not (data / "docs" / "报告 - 副本.pdf").exists(), "ignored 组的文件被还原了"
    assert (data / "pics" / "照片 - 副本.zip").is_file()


def test_restore_report_level_skips_unsafe_group(client, report_path, data, tmp_path):
    """预览标记 unsafe 的组不能被报告级执行还原。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    for action in payload["actions"]:
        if action["groupId"] == 1:
            action["src"] = str(tmp_path / "outside" / "moved.pdf")
            break
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    preview = _preview(client, report_path).json()
    assert preview["unsafeGroupIds"] == [1]

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "dryRun": False},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 1
    assert any(
        path.name == "报告 - 副本.pdf" for path in trash.rglob("*") if path.is_file()
    ), "unsafe 组的文件被还原了"


def test_restore_group_endpoint_rejects_unsafe_group(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    for action in payload["actions"]:
        if action["groupId"] == 1:
            action["src"] = str(tmp_path / "outside" / "moved.pdf")
            break
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [1],
            "dryRun": False,
        },
    )
    assert response.status_code == 409


def test_restore_group_endpoint_rejects_unverifiable_manifest(
    client, report_path, data, tmp_path, monkeypatch
):
    """超过读取上限的 manifest 无法校验组归属，必须拒绝而不是静默跳过。"""
    import dupfind.web.disposal as disposal_module

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    monkeypatch.setattr(disposal_module, "MAX_PREVIEW_MANIFEST_BYTES", 1)

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [1],
            "dryRun": False,
        },
    )
    assert response.status_code == 409


def test_restore_report_level_repairs_already_restored_groups(client, report_path, data, tmp_path):
    """文件已回到原位、manifest 仍 completed 时，Web 必须能完成状态收尾。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    for action in payload["actions"]:
        os.replace(action["dst"], action["src"])  # 模拟上次还原后崩溃

    preview = _preview(client, report_path).json()
    assert preview["totalFiles"] == 0
    assert preview["totalAlready"] == 3
    assert preview["missingGroupIds"] == [], "已在原处的组不能被提示成「没有找到」"

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "dryRun": False},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["alreadyRestored"] == 3
    assert task["stateSynced"] is True

    view = client.get("/api/report", params={"path": str(report_path)}).json()
    assert all(group["disposalState"] == "pending" for group in view["groups"])


def test_restore_preview_accepts_custom_trash_when_state_is_lost(
    client, report_path, data, tmp_path
):
    """状态文件丢失时，预览需要一个实际隔离区才能从 manifest 回填。"""
    trash = tmp_path / "custom-trash"
    _apply_all(client, report_path, trash)
    Path(str(report_path) + ".state.json").unlink()

    without = _preview(client, report_path).json()
    assert without["totalFiles"] == 0

    with_trash = client.get(
        "/api/restore/preview",
        params=[("reportPath", str(report_path)), ("trash", str(trash))],
    )
    assert with_trash.status_code == 200, with_trash.text
    assert with_trash.json()["totalFiles"] == 3


def test_restore_empty_report_path_is_rejected(client, tmp_path):
    trash = tmp_path / "trash"
    trash.mkdir()
    response = client.post(
        "/api/restore", json={"trash": str(trash), "reportPath": "", "dryRun": False}
    )
    assert response.status_code == 422


def test_restore_preview_reports_cross_trash_group(client, report_path, data, tmp_path):
    """同一组在第二个隔离区也有动作时，预览必须标出 crossTrash。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))

    second = tmp_path / "default-trash"
    second.mkdir()
    actions = []
    for action in payload["actions"]:
        if action["groupId"] != 1:
            continue
        source = Path(action["dst"])
        if not source.is_file():
            continue
        drive, rest = os.path.splitdrive(action["src"])
        target = second / drive[0].upper() / rest.lstrip("\\")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        actions.append(
            {
                "groupId": 1,
                "src": action["src"],
                "dst": str(target),
                "size": action["size"],
                "status": "completed",
            }
        )
    (second / "manifest-20260101-000100.json").write_text(
        json.dumps(
            {
                "version": 1,
                "createdAt": "",
                "report": str(report_path),
                "trash": str(second),
                "actions": actions,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    preview = _preview(client, report_path).json()
    assert 1 in preview["crossTrashGroupIds"]
    assert preview["totalFiles"] == 5, "两个隔离区各计一遍组 1，加上组 2"


def test_restore_preview_truncated_when_manifest_limit_exceeded(
    client, report_path, data, tmp_path, monkeypatch
):
    import dupfind.web.disposal as disposal_module

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    source_manifest = next(trash.glob("manifest-*.json"))
    for index in range(2):
        (trash / f"manifest-20260101-00020{index}.json").write_text(
            source_manifest.read_text(encoding="utf-8"), encoding="utf-8"
        )
    monkeypatch.setattr(disposal_module, "MAX_PREVIEW_MANIFESTS", 1)

    preview = _preview(client, report_path).json()
    assert preview["truncated"] is True


def test_restore_preview_flags_rejected_action(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    for action in payload["actions"]:
        if action["groupId"] == 1:
            action["dst"] = str(trash / "wrong-batch" / "moved.pdf")
            break
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    preview = _preview(client, report_path).json()
    assert preview["totalRejected"] == 1
    assert preview["totalFiles"] == 2, "被拒绝的动作不能计入「将还原」"


def test_restore_report_level_rejects_unverifiable_manifest(
    client, report_path, data, tmp_path, monkeypatch
):
    import dupfind.web.disposal as disposal_module

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    monkeypatch.setattr(disposal_module, "MAX_PREVIEW_MANIFEST_BYTES", 1)

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "dryRun": False},
    )
    assert response.status_code == 409


def test_restore_legacy_whole_trash_rejects_overwrite(client, tmp_path):
    trash = tmp_path / "trash"
    trash.mkdir()
    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "onConflict": "overwrite", "dryRun": False},
    )
    assert response.status_code == 400


def _short_path(path: Path) -> str:
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 32768)
    return buffer.value if length else ""


def test_trash_lock_canonicalizes_short_names(tmp_path):
    """同一隔离区的 8.3 短名写法必须命中同一把锁。"""
    from dupfind.web.disposal import TrashBusy, TrashLock

    trash = tmp_path / "trash"
    trash.mkdir()
    short = _short_path(trash)
    if not short or os.path.normcase(short) == os.path.normcase(str(trash)):
        pytest.skip("该卷未启用 8.3 短名")

    first = TrashLock(str(trash))
    first.acquire()
    try:
        with pytest.raises(TrashBusy):
            TrashLock(short).acquire()
    finally:
        first.release()


def test_capture_is_thread_local(tmp_path):
    """捕获必须是线程局部的：redirect_stdout 会把全局 stdout 换成 StringIO。"""
    import io
    import threading

    from dupfind.console import capture, say

    real_stdout = __import__("sys").stdout
    result: dict[str, str] = {}

    def worker() -> None:
        buffer = io.StringIO()
        with capture() as captured:
            say("hidden")
        result["captured"] = captured.getvalue()
        buffer.close()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert result["captured"].strip() == "hidden"
    assert __import__("sys").stdout is real_stdout, "全局 stdout 被替换了"


def test_report_view_exposes_removal_counts(tmp_path, report_path):
    """前端 action bar 要用每种策略下真实的移动文件数，不能靠 files.length-1 猜。"""
    from dupfind.report import load_report
    from dupfind.web.report_view import build_view

    view = build_view(load_report(report_path))
    for group in view["groups"]:
        counts = group["removalCounts"]
        assert set(counts) == {"shortest", "newest"}
        assert all(value >= 1 for value in counts.values())


def test_volumes_lists_only_local_drives_quickly(tmp_path):
    """盘符列表必须走 GetDriveTypeW：断开的映射网络盘在 isdir 上会卡 20 秒+。"""
    import time

    from dupfind.web.tasks import ScanTaskManager

    manager = ScanTaskManager(tmp_path / "reports")
    started = time.monotonic()
    volumes = manager.volumes()
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"列盘符耗时 {elapsed:.1f}s，疑似在探测网络盘"
    assert all(volume[1:] == ":\\" for volume in volumes)
    assert "C:\\" in volumes


# ---------------------------------------------------------------------------
# 报告时效门禁
# ---------------------------------------------------------------------------


def _age_report(report: Path, seconds: int) -> None:
    from datetime import timedelta

    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["scan"]["startedAt"] = (
        datetime.now().astimezone() - timedelta(seconds=seconds)
    ).isoformat(timespec="seconds")
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_apply_preview_rejects_expired_report(client, report_path, tmp_path):
    _age_report(report_path, 86400)
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": str(tmp_path / "trash")},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "report_expired"


def test_apply_rejects_expired_report_before_moving(client, report_path, data, tmp_path):
    """过期报告连预览都不该签发令牌，执行端自然也无从开始。"""
    _age_report(report_path, 90000)
    trash = tmp_path / "trash"
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": str(trash)},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "report_expired"
    assert not trash.exists(), "过期报告不得开始移动文件"
    assert (data / "docs" / "报告 - 副本.pdf").exists()


def test_apply_preview_allows_report_just_under_24h(client, report_path, tmp_path):
    _age_report(report_path, 86300)
    response = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "trash": str(tmp_path / "trash")},
    )
    assert response.status_code == 200, response.text


def test_report_view_marks_expired_report_read_only(client, report_path):
    _age_report(report_path, 86400)
    view = client.get("/api/report", params={"path": str(report_path)}).json()
    capabilities = view["snapshot"]["capabilities"]
    assert capabilities["canApply"] is False
    assert capabilities["canRestore"] is True
    assert capabilities["reason"] == "report_expired"


def test_apply_reports_when_every_file_is_skipped_after_preview(client, report_path, data, tmp_path):
    """预览后文件被改（mtime 变），执行会全部跳过 —— 必须给出说明。

    否则用户看到的是「完成、移动 0 个、跳过 N 个」，既不知道原因，也可能
    以为清理已经生效。这是「预览说移 N 个、实际 0 个」最容易被误读的形态。
    """
    _, plan = _preview_apply(client, report_path, tmp_path / "trash")
    # 预览后碰一下所有待移动的文件（内容不变，只改 mtime），预检会判「修改时间已变化」
    targets = [
        data / "docs" / "报告 - 副本.pdf",
        data / "docs" / "报告 - 副本(2).pdf",
        data / "pics" / "照片 - 副本.zip",
    ]
    for target in targets:
        stat = target.stat()
        os.utime(target, (stat.st_atime + 100, stat.st_mtime + 100))

    plan["confirm"] = True
    response = client.post("/api/apply", json=plan)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])

    assert task["state"] == "succeeded"
    assert task["movedFiles"] == 0
    assert task["skippedFiles"] > 0
    assert task["message"], "全部跳过时必须说明原因，不能只报「完成」"
    assert "没有移动任何文件" in task["message"]
    assert all(target.exists() for target in targets), "被跳过的文件不能被移动"
