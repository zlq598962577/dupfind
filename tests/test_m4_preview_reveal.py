"""M4-B3：预览载荷逐组明细、items 门禁与 ``/api/reveal``。

预览是「确认清单」的唯一数据来源：每组保留谁、移走谁、释放多少、为什么
跳过，都必须在预览里一次给全；执行端只认预览令牌。
"""

from __future__ import annotations

import json
import os
import sys
import time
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


@pytest.fixture
def client(tmp_path: Path, web_client):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    return web_client(app)


def _wait(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/disposal/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("任务超时未结束")


def _preview(client, report_path: Path, trash: Path, **extra):
    payload = {"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)}
    payload.update(extra)
    return client.post("/api/apply/preview", json=payload)


# ---------------------------------------------------------------------------
# 预览载荷
# ---------------------------------------------------------------------------


def test_preview_lists_keeper_and_removals_per_group(client, report_path, tmp_path):
    response = _preview(client, report_path, tmp_path / "trash")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["groupCount"] == 2
    by_id = {row["groupId"]: row for row in body["groups"]}
    assert by_id[1]["keepPath"].endswith("报告.pdf")
    assert {item["path"] for item in by_id[1]["removals"]} == {
        str(report_path.parent / "data" / "docs" / "报告 - 副本.pdf"),
        str(report_path.parent / "data" / "docs" / "报告 - 副本(2).pdf"),
    }
    assert by_id[1]["filesToMove"] == 2
    assert by_id[1]["freedBytes"] == SIZE * 2
    assert by_id[1]["skipped"] is None


def test_preview_marks_skipped_groups_with_stable_code(client, report_path, data, tmp_path):
    from dupfind.web.server import create_app  # noqa: F401

    # 组 2 里的副本先被手动移走：预览应把该组标成 single_cluster 或跳过
    os.unlink(data / "pics" / "照片 - 副本.zip")
    body = _preview(client, report_path, tmp_path / "trash").json()
    skipped = {row["groupId"]: row for row in body["groups"] if row["skipped"]}
    # 文件缺失不会让 build_plan 跳过（缺失在预览的 missingFiles 里），
    # 这里确认「跳过」字段有稳定码而不是中文
    for row in skipped.values():
        assert isinstance(row["skipped"], str) and row["skipped"].isascii()
    assert body["missingFiles"] >= 1


def test_preview_items_requires_keeper_from_report_cluster(client, report_path, data, tmp_path):
    """显式 keeper 不在该组里 → 该组被跳过并给 invalid_keeper 码。"""
    response = _preview(
        client,
        report_path,
        tmp_path / "trash",
        items=[{"groupId": 1, "keepPath": str(data / "docs" / "not-exists.pdf")}],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    row = next(item for item in body["groups"] if item["groupId"] == 1)
    assert row["skipped"] == "invalid_keeper"
    assert row["keepPath"] is None


def test_preview_items_selects_explicit_keeper(client, report_path, data, tmp_path):
    chosen = str(data / "docs" / "报告 - 副本(2).pdf")
    response = _preview(
        client, report_path, tmp_path / "trash", items=[{"groupId": 1, "keepPath": chosen}]
    )
    assert response.status_code == 200, response.text
    body = response.json()
    row = next(item for item in body["groups"] if item["groupId"] == 1)
    assert row["keepPath"] == chosen
    assert chosen not in {item["path"] for item in row["removals"]}
    assert body["planToken"]["items"][0]["keepPath"] == chosen


def test_preview_items_limits_batch_size(client, report_path, tmp_path):
    items = [{"groupId": index} for index in range(1, 102)]
    response = _preview(client, report_path, tmp_path / "trash", items=items)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "batch_limit_exceeded"


def test_preview_items_rejects_duplicate_group(client, report_path, tmp_path):
    items = [{"groupId": 1}, {"groupId": 1}]
    response = _preview(client, report_path, tmp_path / "trash", items=items)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "config_invalid"


def test_preview_items_empty_is_valid_but_issues_no_token(client, report_path, tmp_path):
    response = _preview(client, report_path, tmp_path / "trash", items=[])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["groupCount"] == 0
    assert body["planId"] is None
    assert body["planToken"] is None


def test_apply_with_explicit_keeper_moves_the_other_cluster(client, report_path, data, tmp_path):
    """端到端：预览改选 keeper，执行时移动的是其余簇，改选的簇留在原地。"""
    chosen = str(data / "docs" / "报告 - 副本(2).pdf")
    preview = _preview(
        client, report_path, tmp_path / "trash", items=[{"groupId": 1, "keepPath": chosen}]
    ).json()
    started = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert started.status_code == 200, started.text
    task = _wait(client, started.json()["id"])
    assert task["state"] == "succeeded", task
    assert Path(chosen).is_file(), "用户改选的保留项被移走了"
    assert not (data / "docs" / "报告.pdf").exists()
    assert not (data / "docs" / "报告 - 副本.pdf").exists()


# ---------------------------------------------------------------------------
# /api/reveal
# ---------------------------------------------------------------------------


def test_reveal_accepts_report_file(client, report_path, data, monkeypatch):
    import dupfind.web.reveal as reveal_module

    launched: list[list[str]] = []

    class _Fake:
        def __init__(self, args, **kwargs):
            launched.append(list(args))

    monkeypatch.setattr(reveal_module.subprocess, "Popen", _Fake)
    target = str(data / "docs" / "报告.pdf")
    response = client.post("/api/reveal", json={"reportPath": str(report_path), "path": target})
    assert response.status_code == 200, response.text
    assert response.json()["revealed"] is True
    assert launched == [["explorer", f"/select,{target}"]]


def test_reveal_rejects_path_outside_report(client, report_path, tmp_path):
    response = client.post(
        "/api/reveal",
        json={"reportPath": str(report_path), "path": str(tmp_path / "not-in-report.txt")},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "report_invalid"


def test_reveal_rejects_relative_and_unc(client, report_path, data):
    for path in ("docs\\报告.pdf", r"\\server\share\a.pdf", r"C:\Windows\notepad.exe"):
        response = client.post("/api/reveal", json={"reportPath": str(report_path), "path": path})
        assert response.status_code == 422, path


def test_reveal_rejects_missing_file(client, report_path, data):
    target = str(data / "docs" / "报告.pdf")
    os.unlink(target)
    response = client.post("/api/reveal", json={"reportPath": str(report_path), "path": target})
    assert response.status_code == 422
    assert "不存在" in response.json()["detail"]["message"]


def test_reveal_never_launches_shell_metacharacters(client, report_path, data, monkeypatch):
    """路径里带 & 等 shell 元字符时不能被当成命令分隔符：只走参数列表。"""
    import dupfind.web.reveal as reveal_module

    weird = data / "docs" / "a & b (1).pdf"
    weird.write_bytes(b"x" * SIZE)
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["groups"][0]["files"][0]["path"] = str(weird)
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    launched: list[list[str]] = []

    class _Fake:
        def __init__(self, args, **kwargs):
            launched.append(list(args))

    monkeypatch.setattr(reveal_module.subprocess, "Popen", _Fake)
    response = client.post("/api/reveal", json={"reportPath": str(report_path), "path": str(weird)})
    assert response.status_code == 200, response.text
    assert launched[0][1] == f"/select,{weird}"
