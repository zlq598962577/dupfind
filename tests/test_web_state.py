"""Web 视图的分类 / 忽略清单 / 处置状态与取消接口。"""

from __future__ import annotations

import json
import sys
import threading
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
    from web_fixtures import make_app

    # 报告目录、配置、缓存与忽略清单都必须落在 tmp_path：默认值按工作目录
    # 解析，测试会读写仓库根目录。
    return web_client(make_app(tmp_path))


@pytest.fixture(autouse=True)
def _default_trash_in_tmp(monkeypatch, tmp_path: Path):
    """视图回填会扫描「默认隔离区」，钉到 tmp_path 才 hermetic。

    不钉的话，``/api/report`` 会去读宿主真实的 ``<盘符>:\\_dupfind_trash``：
    既可能因残留 manifest 让用例不可复现，也让「墓碑压制回填」这类用例
    根本看不到本次处置写下的 manifest。
    """
    target = str(tmp_path / "trash")
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: target)
    monkeypatch.setattr("dupfind.web.disposal.default_trash_for", lambda root: target)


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


def _view(client, report_path: Path) -> dict:
    response = client.get("/api/report", params={"path": str(report_path)})
    assert response.status_code == 200, response.text
    return response.json()


def _preview(client, report_path: Path, tmp_path: Path, **extra) -> dict:
    payload = {
        "reportPath": str(report_path),
        "keep": "shortest",
        "trash": str(tmp_path / "trash"),
    }
    payload.update(extra)
    response = client.post("/api/apply/preview", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _start_apply(client, report_path: Path, tmp_path: Path, *, confirm: bool = True, **extra):
    """预览拿计划令牌，再执行；执行端只认预览签发的那一份。"""
    preview = _preview(client, report_path, tmp_path, **extra)
    return client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": confirm},
    )


def _apply(client, report_path: Path, tmp_path: Path, **extra) -> dict:
    response = _start_apply(client, report_path, tmp_path, **extra)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    return task


def _set_state(client, report_path: Path, group_id: int, state: str):
    return client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": group_id, "state": state},
    )


def _states(client, report_path: Path) -> dict[int, str]:
    return {
        group["id"]: group["disposalState"] for group in _view(client, report_path)["groups"]
    }


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


def test_view_exposes_categories_labels_and_state(client, report_path):
    view = _view(client, report_path)
    assert view["summary"]["groups"] == 2
    assert view["summary"]["userGroups"] == 2
    assert view["summary"]["hiddenByTypeGroups"] == 0
    assert view["categoryLabels"]["program"] == "程序"
    assert "image" in view["userCategories"]
    assert {group["category"] for group in view["groups"]} == {"document", "archive"}
    assert {item["dir"] for item in view["topDirs"]} == {"data"}
    assert view["state"]["identityOk"] is True
    assert all(group["disposalState"] == "pending" for group in view["groups"])


def test_meta_exposes_ignore_path(client, tmp_path):
    meta = client.get("/api/meta").json()
    assert meta["ignorePath"] == str(tmp_path / "dupfind-ignore.json")


def test_meta_defaults_match_ui_thorough_mode(client):
    """后端默认值必须与前端默认选中的「按内容核对」一致，避免两处口径打架。"""
    defaults = client.get("/api/meta").json()["defaults"]
    assert defaults["contentOnly"] is True
    assert defaults["noHash"] is False


def _wait_scan(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/scan/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("扫描任务超时未结束")


def _scan_task(client, root: Path, **payload) -> dict:
    started = client.post("/api/scan", json={"root": str(root), "minSize": "1KB", **payload})
    assert started.status_code == 200, started.text
    task = _wait_scan(client, started.json()["id"])
    assert task["state"] == "succeeded", task
    return task


def test_scan_payload_defaults_to_content_mode(client, tmp_path):
    """请求体不带 contentOnly 时按内容核对：改名副本也能确认。

    前端每次都会显式发送该字段，这里守的是「默认值与 UI 一致」这条契约，
    以及不带字段的旧脚本不会悄悄退回名字规则。
    """
    root = tmp_path / "scan-default"
    root.mkdir()
    for name in ("img1.jpg", "img12.jpg"):
        write_file(root / name)

    task = _scan_task(client, root)
    assert task["contentOnly"] is True
    assert task["options"]["mode"] == "content"

    report = json.loads(Path(task["reportPath"]).read_text(encoding="utf-8"))
    assert [(group["status"], len(group["files"])) for group in report["groups"]] == [
        ("confirmed", 2)
    ]


def test_scan_payload_explicit_fast_mode_keeps_name_filtering(client, tmp_path):
    """显式 contentOnly=false（快速模式）仍按名字规则筛候选：改名副本不确认。"""
    root = tmp_path / "scan-fast"
    root.mkdir()
    for name in ("img1.jpg", "img12.jpg"):
        write_file(root / name)

    task = _scan_task(client, root, contentOnly=False)
    assert task["contentOnly"] is False
    assert task["options"]["mode"] == "name"

    report = json.loads(Path(task["reportPath"]).read_text(encoding="utf-8"))
    assert report["groups"] == []


def test_view_exposes_coverage_when_report_has_it(client, tmp_path, data):
    """新报告带 scan.coverage → 视图顶层原样给出，前端据此渲染覆盖账。"""
    from dupfind.contracts import COVERAGE_PARTITIONS, COVERAGE_TOTAL_KEY

    counts = {name: 0 for name in COVERAGE_PARTITIONS}
    counts["contentCompared"] = 3
    counts[COVERAGE_TOTAL_KEY] = 3
    report = write_report(
        tmp_path,
        [[data / "docs" / "报告.pdf", data / "docs" / "报告 - 副本.pdf"]],
        coverage=counts,
    )
    view = _view(client, report)
    assert view["coverage"] == counts


def test_view_coverage_is_none_for_old_report(client, report_path):
    """旧报告没有 scan.coverage → 顶层为 None，前端显示「无记录」而不是 0。"""
    view = _view(client, report_path)
    assert view["coverage"] is None


# ---------------------------------------------------------------------------
# 忽略清单
# ---------------------------------------------------------------------------


def test_ignore_endpoint_hides_files_and_excludes_them_from_disposal(
    client, report_path, data, tmp_path
):
    added = client.post("/api/ignore", json={"path": str(data / "docs")})
    assert added.status_code == 200, added.text
    assert added.json()["directories"] == [str(data / "docs")]

    view = _view(client, report_path)
    assert view["summary"]["groups"] == 1
    assert view["summary"]["ignoredGroups"] == 1
    assert view["summary"]["ignoredFiles"] == 3
    assert [group["id"] for group in view["groups"]] == [2]
    assert view["ignore"]["directories"][0]["path"] == str(data / "docs")
    assert view["ignore"]["directories"][0]["groups"] == 1

    preview = _preview(client, report_path, tmp_path, groupIds=[1, 2])
    assert preview["groupCount"] == 1
    assert {"reason": "组内文件位于忽略目录", "groups": 1} in preview["skippedByReason"]

    removed = client.delete("/api/ignore", params={"path": str(data / "docs")})
    assert removed.status_code == 200
    assert removed.json()["directories"] == []
    assert _view(client, report_path)["summary"]["groups"] == 2


def test_ignore_endpoint_rejects_drive_root(client):
    response = client.post("/api/ignore", json={"path": "C:\\"})
    assert response.status_code == 400


def test_ignore_endpoint_rejects_relative_path(client):
    response = client.post("/api/ignore", json={"path": "relative\\dir"})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 手动状态
# ---------------------------------------------------------------------------


def test_report_state_endpoint_marks_group_ignored(client, report_path, tmp_path):
    response = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 1, "state": "ignored"},
    )
    assert response.status_code == 200, response.text

    view = _view(client, report_path)
    by_id = {group["id"]: group for group in view["groups"]}
    assert by_id[1]["disposalState"] == "ignored"
    assert view["summary"]["disposal"]["ignored"] == 1
    assert view["summary"]["savingsBytes"] == SIZE, "已忽略的组不再计入可节省空间"

    preview = _preview(client, report_path, tmp_path, groupIds=[1])
    assert preview["groupCount"] == 0
    assert preview["skippedByReason"] == [{"reason": "已处置或已忽略", "groups": 1}]

    restored = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 1, "state": "pending"},
    )
    assert restored.status_code == 200
    assert {group["id"]: group for group in _view(client, report_path)["groups"]}[1]["disposalState"] == "pending"


def test_report_state_rejects_unknown_group(client, report_path):
    response = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 999, "state": "ignored"},
    )
    assert response.status_code == 404


def test_report_state_rejects_unknown_state(client, report_path):
    """手动入口不能写 handled/partial：它们只能由处置结果或 manifest 产生。"""
    for state in ("handled", "partial", "bogus"):
        response = client.post(
            "/api/report/state",
            json={"reportPath": str(report_path), "groupId": 1, "state": state},
        )
        assert response.status_code == 422, (state, response.text)
        detail = response.json()["detail"]
        assert detail["code"] == "state_invalid"
        assert detail["current"]["allowed"] == ["ignored", "pending"]
    view = _view(client, report_path)
    assert all(group["disposalState"] == "pending" for group in view["groups"])
    assert not Path(str(report_path) + ".state.json").exists(), "被拒绝的请求不能写状态文件"


def test_report_state_rebuilds_state_file_from_another_scan(client, report_path):
    """旧扫描留下的状态文件不能让人永久 409：标记应覆盖为新身份。"""
    from dupfind.report_state import state_path_for

    state_path_for(report_path).write_text(
        json.dumps(
            {
                "version": 1,
                "identity": {
                    "root": r"Z:\\",
                    "startedAt": "2000-01-01T00:00:00+08:00",
                    "filesScanned": 0,
                    "groups": 0,
                },
                "groups": {},
            }
        ),
        encoding="utf-8",
    )
    response = client.post(
        "/api/report/state",
        json={"reportPath": str(report_path), "groupId": 1, "state": "ignored"},
    )
    assert response.status_code == 200, response.text

    view = _view(client, report_path)
    assert view["state"]["identityOk"] is True
    by_id = {group["id"]: group for group in view["groups"]}
    assert by_id[1]["disposalState"] == "ignored"


# ---------------------------------------------------------------------------
# 处置后状态回写
# ---------------------------------------------------------------------------


def test_apply_marks_handled_and_refreshed_view_keeps_it(client, report_path, tmp_path):
    started = _start_apply(client, report_path, tmp_path, groupIds=[1])
    assert started.status_code == 200, started.text
    task = _wait(client, started.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["stateWritten"] is True
    assert task["handledGroupIds"] == [1]
    assert task["partialGroupIds"] == []

    view = _view(client, report_path)
    by_id = {group["id"]: group for group in view["groups"]}
    assert by_id[1]["disposalState"] == "handled"
    assert by_id[1]["disposal"]["movedFiles"] == 2
    assert by_id[2]["disposalState"] == "pending"
    assert view["summary"]["disposal"]["handled"] == 1
    assert view["summary"]["disposal"]["pending"] == 1
    assert view["summary"]["savingsBytes"] == SIZE, "已处置的组不再计入可节省空间"
    # 目录面板必须与顶部汇总同口径，否则清完一个目录后它还显示几 GB 可节省
    assert {item["dir"]: item["savingsBytes"] for item in view["topDirs"]} == {"data": SIZE}

    preview = _preview(client, report_path, tmp_path, groupIds=[1])
    assert preview["groupCount"] == 0
    assert preview["skippedByReason"] == [{"reason": "已处置或已忽略", "groups": 1}]


def test_cancel_endpoint_stops_a_running_apply(client, report_path, tmp_path, monkeypatch):
    """停止只在组边界生效；任务状态必须变成 cancelled 并如实收尾。"""
    import dupfind.web.disposal as disposal_module

    started = threading.Event()

    def blocking_execute(document, plan, options, **kwargs):
        started.set()
        stop = kwargs["should_stop"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not stop():
            time.sleep(0.01)
        stats = kwargs["stats"]
        if stop():
            stats.cancelled = True
        return stats

    monkeypatch.setattr(disposal_module, "execute_plan", blocking_execute)

    response = _start_apply(client, report_path, tmp_path)
    assert response.status_code == 200, response.text
    task_id = response.json()["id"]
    assert started.wait(5), "后台任务没有开始"

    cancelled = client.post(f"/api/disposal/{task_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] is True

    task = _wait(client, task_id)
    assert task["state"] == "cancelled"
    assert task["message"] and "已停止" in task["message"]

    again = client.post(f"/api/disposal/{task_id}/cancel")
    assert again.status_code == 200
    assert again.json()["cancelled"] is False


def test_preview_reports_missing_and_estimated_fields(client, report_path, tmp_path):
    preview = _preview(client, report_path, tmp_path, verifyContent=False)
    assert preview["missingFiles"] == 0
    assert "estimatedSeconds" in preview
    assert preview["skippedByReason"] == []


def test_scan_task_exposes_coverage_when_finished(client, tmp_path):
    """扫描任务完成后 snapshot 带 coverage，前端据此在进度框里显示覆盖账。"""
    from dupfind.contracts import COVERAGE_PARTITIONS, COVERAGE_TOTAL_KEY

    root = tmp_path / "scan-root"
    root.mkdir()
    for name in ("报告.pdf", "报告-副本.pdf"):
        write_file(root / name)

    started = client.post(
        "/api/scan",
        json={"root": str(root), "minSize": "1KB", "noHash": False, "contentOnly": False},
    )
    assert started.status_code == 200, started.text
    task_id = started.json()["id"]

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        task = client.get(f"/api/scan/{task_id}").json()
        if task["state"] != "running":
            break
        time.sleep(0.05)
    else:
        raise AssertionError("扫描任务超时未结束")

    assert task["state"] == "succeeded", task
    coverage = task["coverage"]
    assert coverage is not None
    assert coverage[COVERAGE_TOTAL_KEY] == 2
    assert coverage["contentCompared"] == 2
    assert sum(coverage[name] for name in COVERAGE_PARTITIONS) == coverage[COVERAGE_TOTAL_KEY]


# ---------------------------------------------------------------------------
# 恢复为待处理：状态失同步的手工兜底（契约 §13.2）
# ---------------------------------------------------------------------------


def _make_partial(client, report_path: Path, tmp_path: Path, data: Path) -> dict:
    """让组 1 处置成 partial：一份副本在执行前被改坏，其余正常移走。

    返回任务快照。改坏的那份不参与移动（预检按大小/内容拒绝），因此
    `blocked > 0`、状态记为 partial，而不是 handled。
    """
    target = data / "docs" / "报告 - 副本(2).pdf"
    preview = _preview(client, report_path, tmp_path, groupIds=[1], verifyContent=False)
    target.write_bytes(b"y" * (SIZE + 1))
    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": preview["planToken"], "confirm": True},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    return task


def test_reset_handled_group_to_pending(client, report_path, tmp_path):
    """handled → pending：视图回到待处理，重新计入可节省空间，可再次预览。"""
    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _states(client, report_path)[1] == "handled"

    response = _set_state(client, report_path, 1, "pending")
    assert response.status_code == 200, response.text

    view = _view(client, report_path)
    by_id = {group["id"]: group for group in view["groups"]}
    assert by_id[1]["disposalState"] == "pending"
    assert by_id[1]["disposal"] is None, "墓碑在视图里必须和从未处理过一样"
    assert view["summary"]["disposal"]["pending"] == 2
    # 组 1（三份，8192）+ 组 2（两份，4096）都重新计入
    assert view["summary"]["savingsBytes"] == SIZE * 3, "恢复后本组重新计入可节省空间"

    # 文件仍在隔离区：报告记的是原路径，预览照常列出，但如实标出「缺失」。
    # 执行期一个都不会移动（契约 §13.2）。
    preview = _preview(client, report_path, tmp_path, groupIds=[1])
    assert preview["missingFiles"] == 2, "两份副本的原路径都不在磁盘上"
    row = next(item for item in preview["groups"] if item["groupId"] == 1)
    assert row["skipped"] is None and row["filesToMove"] == 2
    assert not any(Path(item["path"]).exists() for item in row["removals"])

    task = _apply(client, report_path, tmp_path, groupIds=[1])
    assert task["movedFiles"] == 0, "文件已在隔离区，绝不能被再移一次"
    # apply 任务的快照不单独统计缺失（既有行为：计入 skippedFiles）
    assert task["skippedFiles"] == 2
    # 既有口径：moved == 0 且 blocked == 0 → 重新标回 handled，与磁盘事实一致
    assert _states(client, report_path)[1] == "handled"


def test_reset_partial_group_to_pending(client, report_path, tmp_path, data):
    """partial → pending：同样允许，且处置计数一并清掉。"""
    task = _make_partial(client, report_path, tmp_path, data)
    assert task["partialGroupIds"] == [1], task
    assert _states(client, report_path)[1] == "partial"

    response = _set_state(client, report_path, 1, "pending")
    assert response.status_code == 200, response.text

    view = _view(client, report_path)
    by_id = {group["id"]: group for group in view["groups"]}
    assert by_id[1]["disposalState"] == "pending"
    assert by_id[1]["disposal"] is None
    assert view["summary"]["disposal"]["partial"] == 0
    assert view["summary"]["savingsBytes"] == SIZE * 3

    # 被移走的那份在隔离区（预览里算缺失），留在原处的那份可正常处置
    preview = _preview(client, report_path, tmp_path, groupIds=[1])
    assert preview["missingFiles"] == 1
    assert preview["fileCount"] == 2, "缺失文件仍计入计划，执行期跳过"


def test_reset_keeps_other_groups_untouched(client, report_path, tmp_path):
    """只改目标组：另一组的 handled 记录与汇总数字不受影响。"""
    _apply(client, report_path, tmp_path)
    assert _states(client, report_path) == {1: "handled", 2: "handled"}

    assert _set_state(client, report_path, 1, "pending").status_code == 200

    view = _view(client, report_path)
    assert _states(client, report_path) == {1: "pending", 2: "handled"}
    assert view["summary"]["disposal"]["handled"] == 1
    assert view["summary"]["savingsBytes"] == SIZE * 2, "组 1 三份重新计入；组 2 仍已处置，不计入"


def test_pending_tombstone_suppresses_manifest_backfill(client, report_path, tmp_path):
    """墓碑压制 manifest 回填：即使隔离区里仍有该组的 completed 动作。"""
    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _set_state(client, report_path, 1, "pending").status_code == 200

    # 直接问底层：状态文件 + manifest 的合并结论仍是 pending，而不是被回填成 handled
    from dupfind.report import load_report
    from dupfind.report_state import load_effective_state

    document = load_report(report_path)
    effective = load_effective_state(document, trash=str(tmp_path / "trash"))
    assert effective.state_of(1) == "pending"
    assert 1 not in effective.skip_ids(), "墓碑组必须重新可处置"
    assert _states(client, report_path)[1] == "pending"


def test_pending_group_is_not_restorable_from_results_page(client, report_path, tmp_path, data):
    """墓碑组不再属于还原目标：前端必须先还原、再恢复（契约 §13.2 副作用）。"""
    trash = tmp_path / "trash"
    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _set_state(client, report_path, 1, "pending").status_code == 200

    preview = client.get(
        "/api/restore/preview", params={"reportPath": str(report_path), "trash": str(trash)}
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["groupIds"] == []

    rejected = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [1],
            "dryRun": False,
        },
    )
    assert rejected.status_code == 409, rejected.text
    assert (data / "docs" / "报告 - 副本.pdf").exists() is False, "被拒绝的还原不能动文件"


def test_state_file_deleted_externally_backfill_marks_handled_again(client, report_path, tmp_path):
    """状态文件被外部删除后，manifest 回填会把组重新标回 handled（既有语义）。"""
    from dupfind.report_state import state_path_for

    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _set_state(client, report_path, 1, "pending").status_code == 200
    assert _states(client, report_path)[1] == "pending"

    state_path_for(report_path).unlink()
    assert _states(client, report_path)[1] == "handled", "墓碑随状态文件一起丢失"


def test_state_file_corrupted_externally_backfill_marks_handled_again(client, report_path, tmp_path):
    """状态文件损坏同样按「没有状态」处理：manifest 兜底重新标回 handled。"""
    from dupfind.report_state import state_path_for

    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _set_state(client, report_path, 1, "pending").status_code == 200

    state_path_for(report_path).write_text("{not json", encoding="utf-8")
    assert _states(client, report_path)[1] == "handled"


def test_reset_then_apply_again_after_files_were_restored(client, report_path, tmp_path, data):
    """文件已还原回原处后，恢复为待处理可以让它们再次进入正常处置流程。"""
    trash = tmp_path / "trash"
    _apply(client, report_path, tmp_path, groupIds=[1])
    assert (data / "docs" / "报告 - 副本.pdf").exists() is False

    restored = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "groupIds": [1], "dryRun": False},
    )
    assert restored.status_code == 200, restored.text
    assert _wait(client, restored.json()["id"])["state"] == "succeeded"
    assert _states(client, report_path)[1] == "pending", "还原后状态已自动回填"
    assert (data / "docs" / "报告 - 副本.pdf").is_file()

    # 还原回填是自动的；这里再手动恢复一次必须是幂等的，不能把组弄坏
    assert _set_state(client, report_path, 1, "pending").status_code == 200

    task = _apply(client, report_path, tmp_path, groupIds=[1])
    assert task["handledGroupIds"] == [1]
    assert task["movedFiles"] == 2, "还原回来的两份副本应被再次移入隔离区"
    assert (data / "docs" / "报告 - 副本.pdf").exists() is False
    assert _states(client, report_path)[1] == "handled"


def test_reset_recovers_when_restore_state_sync_failed(client, report_path, tmp_path, data, monkeypatch):
    """完整流程：还原落盘但状态同步失败 → 页面仍显示已处置 → 手动纠正。

    这正是 GAP-ANALYSIS §5 P2 描述的场景：`sync_after_restore` 失败时
    manifest 已是 restored、文件已回到原处，但结果页仍显示 handled；此前
    用户只能走 CLI 或手改 state.json。
    """
    import dupfind.report_state as report_state_module

    trash = tmp_path / "trash"
    _apply(client, report_path, tmp_path, groupIds=[1])

    # 让同步失败：文件照常还原，但状态不更新（manifest 已落 restored）。
    # restore.py 在函数体内 `from .report_state import sync_after_restore`，
    # 因此必须打在 report_state 模块上；用 context 是为了退出时只撤销这一处，
    # 不连 autouse fixture 的默认隔离区补丁一起撤掉。
    with monkeypatch.context() as patched:
        patched.setattr(report_state_module, "sync_after_restore", lambda *a, **k: False)

        restored = client.post(
            "/api/restore",
            json={"trash": str(trash), "reportPath": str(report_path), "groupIds": [1], "dryRun": False},
        )
        assert restored.status_code == 200, restored.text
        task = _wait(client, restored.json()["id"])
        assert task["state"] == "succeeded", task
        assert task["restoredFiles"] == 2
        assert task["stateSynced"] is False
        assert "处置状态未能同步" in (task["message"] or "")

        # 文件已经在原处，但页面还说是 handled —— 用户看到的与磁盘事实不符
        assert (data / "docs" / "报告 - 副本.pdf").is_file()
        assert (data / "docs" / "报告 - 副本(2).pdf").is_file()
        assert _states(client, report_path)[1] == "handled"

        # Web 手工纠正：只改状态，不动文件
        corrected = _set_state(client, report_path, 1, "pending")
        assert corrected.status_code == 200, corrected.text
        assert _states(client, report_path)[1] == "pending"
        assert (data / "docs" / "报告 - 副本.pdf").is_file(), "纠正不能移动文件"

    # 纠正后组重新可处置，且再次处置仍走完整的预览 → 令牌 → 复核
    task = _apply(client, report_path, tmp_path, groupIds=[1])
    assert task["handledGroupIds"] == [1]
    assert task["movedFiles"] == 2
    assert (data / "docs" / "报告 - 副本.pdf").exists() is False
    assert _states(client, report_path)[1] == "handled"


def test_reset_does_not_bypass_preview_token(client, report_path, tmp_path):
    """恢复为待处理不签发令牌：再次处置仍必须先预览，直接执行一律拒绝。"""
    _apply(client, report_path, tmp_path, groupIds=[1])
    assert _set_state(client, report_path, 1, "pending").status_code == 200

    response = client.post("/api/apply", json={"planId": None, "planToken": None, "confirm": True})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "preview_required"
