r"""M4-T1：处置链路端到端一致性回归。

预览是唯一生成计划的地方，执行只认 ``{planId, planToken, confirm}``。本文件
跨 ``web/plan.py``、``web/gate.py``、``web/server.py``、``web/disposal.py``
与 ``apply.py`` 验证这条链路的不变量：

* 批量上限：99/100 组合法，101 组与 ``MAX_TOKEN_PATHS`` 超限一律
  ``batch_limit_exceeded``，且拒绝时不留计划条目、不建隔离区/锁文件；
* 报告指纹：内容（同 size 同 mtime，sha256 兜底）、大小、mtime 三种漂移，
  24h 到期与 partial 报告；
* 混合批次：可移动组、含敏感路径（硬保护）组、被占用文件组、已忽略组同批
  执行时只移动合法子集，任务返回值与状态回填计数必须与预览一致；
* 不同组落在不同隔离区：``multiTrash`` / ``involvedTrashes`` 与旧
  ``/api/restore`` 的 ``groups_missing_from_trash`` 拒绝语义；
* 令牌篡改：换 keeper、换 removals、大小写变体、``..``、跨报告复用、重复
  路径，全部 ``plan_changed``，绝不放行；
* 一次性：顺序重放与 8 路并发双击都只有一次成功；
* coverage：partial 报告 ``report_partial``；损坏 coverage ``report_invalid``；
  旧报告缺 coverage 时按契约 §12 保持可读可执行（与本任务口述要求的差异见
  ``test_missing_coverage_old_report_stays_readable_per_contract``）。

Windows 手工矩阵（本文件不覆盖，发布前仍需人工在真机验证）：

1. 标准用户（非管理员）账户：默认隔离区回退到 ``%LOCALAPPDATA%`` 后仍能
   预览、执行、还原；
2. 真实硬链接（``mklink /H``）与 junction（含把隔离区做成 junction）下的
   物理簇合并、keeper 选择与 ``inTrash`` 判定；
3. 超过 260 字符的长路径（含 ``\\?\`` 前缀）的扫描/移动/还原；
4. 只读属性文件，以及被 Explorer/杀毒软件占用的文件（本文件只用
   ``win32.open_exclusive`` 模拟独占占用，未覆盖只读属性）；
5. 可移动盘（U 盘/移动硬盘）上的扫描根与同盘隔离区，以及拔出设备后的报错；
6. 无权限目录（拒绝访问）在扫描、预览、执行三处的跳过与计数；
7. OneDrive 占位文件（cloud files/重解析点）不被误移。

这些项需要真实设备、账户与文件系统状态，自动化测试无法替代。
"""

from __future__ import annotations

import json
import ntpath
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from report_fixtures import SIZE, report_entry, write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


def _make_app(tmp_path: Path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    return create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )


@pytest.fixture
def client(tmp_path: Path, web_client):
    return web_client(_make_app(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path):
    """默认隔离区指到 tmp_path。

    否则预览会去扫宿主机的 ``<盘符>:\\_dupfind_trash``；历史残留会让
    ``inTrash`` 判定与测试数据互相污染。``report_state`` 的兜底同样要替换，
    它的 ``_default_trash`` 是独立实现，不受 disposal 的 monkeypatch 影响。
    """
    target = str(tmp_path / "default-trash")
    monkeypatch.setattr("dupfind.web.disposal.default_trash_for", lambda root: target)
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: target)
    monkeypatch.setattr("dupfind.report_state._default_trash", lambda root: target)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """两组常规确认重复文件：组 1 三份、组 2 两份。"""
    root = tmp_path / "data"
    root.mkdir()
    for name in ("报告.pdf", "报告 - 副本.pdf", "报告 - 副本(2).pdf"):
        write_file(root / "docs" / name)
    for name in ("照片.zip", "照片 - 副本.zip"):
        write_file(root / "pics" / name)
    return root


def _standard_groups(data: Path) -> list[list[Path]]:
    return [
        [
            data / "docs" / "报告.pdf",
            data / "docs" / "报告 - 副本.pdf",
            data / "docs" / "报告 - 副本(2).pdf",
        ],
        [data / "pics" / "照片.zip", data / "pics" / "照片 - 副本.zip"],
    ]


@pytest.fixture
def report_path(tmp_path: Path, data: Path) -> Path:
    return write_report(tmp_path, _standard_groups(data))


def _pair(root: Path, index: int) -> list[Path]:
    folder = root / f"g{index:03d}"
    return [write_file(folder / f"a-{index}.bin"), write_file(folder / f"b-{index}.bin")]


def _virtual_entry(path: str, file_id: str) -> dict:
    """只作为数据写进报告的条目，不 stat、不读写目标路径。

    用于 ``C:\\Windows`` 这类硬保护路径：保护判定是纯路径语法，测试不需要
    也不应该在系统目录里创建文件。
    """
    return {
        "path": path,
        "normalizedName": Path(path).stem,
        "mtime": "2025-01-01T00:00:00+08:00",
        "fileId": file_id,
        "shared": False,
        "unstable": False,
        "sizeOnDisk": SIZE,
    }


def _write_custom_report(tmp_path: Path, groups: list[list[dict]], name: str) -> Path:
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
            "partial": False,
        },
        "groups": [
            {
                "id": index,
                "status": "confirmed",
                "size": SIZE,
                "savingsBytes": SIZE * (len(group) - 1),
                "files": group,
            }
            for index, group in enumerate(groups, start=1)
        ],
    }
    report = tmp_path / name
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return report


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
        json={
            "planId": preview["planId"],
            "planToken": preview["planToken"],
            "confirm": confirm,
        },
    )


def _wait(client, task_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/disposal/{task_id}")
        assert response.status_code == 200, response.text
        task = response.json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("处置任务超时未结束")


def _assert_error(response, status: int, code: str) -> dict:
    """契约错误必须是具体 HTTP 状态 + 具体机器码，不能只断言 4xx。"""
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, dict), f"错误体不是契约形状: {response.text}"
    assert detail["code"] == code, detail
    return detail


def _lock_file(trash: Path) -> Path:
    return Path(trash).parent / f".{Path(trash).name}.lock"


def _assert_no_plan_side_effects(client, trash: Path) -> None:
    """被拒绝的预览不得留下计划条目、隔离区目录或锁文件。"""
    assert len(client.app.state.plans) == 0
    assert not Path(trash).exists()
    assert not _lock_file(trash).exists()


def _assert_plan_preserved(client, preview: dict, trash: Path) -> None:
    """校验失败不消耗计划：用户补上正确的参数后还能直接执行。"""
    assert client.app.state.plans.get(preview["planId"]) is not None
    assert not Path(trash).exists()
    assert not _lock_file(trash).exists()


def _token(preview: dict):
    from dupfind.contracts import PlanToken

    return PlanToken.from_dict(preview["planToken"])


def _forge(base, *, items=None, groups=None):
    """用公开算法重新签发一份「自洽」的令牌（digest 与内容匹配）。

    真实授权依赖服务端保存的 PreparedPlan，而不是 digest 本身；这类令牌
    必须被 ``_payload_matches`` 拦成 ``plan_changed``。
    """
    from dupfind.contracts import PlanToken

    return PlanToken.create(
        report=base.report,
        protection=base.protection,
        policy=base.policy,
        items=base.items if items is None else items,
        groups=base.groups if groups is None else groups,
        previewed_at=base.previewed_at,
    )


# ---------------------------------------------------------------------------
# 1. 批量上限：99 / 100 / 101 与 MAX_TOKEN_PATHS
# ---------------------------------------------------------------------------


def test_preview_accepts_99_and_100_groups(tmp_path, client):
    """业务上限是 100 组：99 与 100 都必须能签发令牌并执行。

    100 组恰好触发 ``CONFIRM_THRESHOLD_GROUPS``：缺 ``confirm`` 时要
    ``preview_required`` + ``confirmRequired``，且不能消耗计划。
    """
    root = tmp_path / "many"
    root.mkdir()
    groups = [_pair(root, index) for index in range(101)]
    trash = tmp_path / "trash"
    report99 = write_report(tmp_path, groups[:99], name="report-99.json")
    report100 = write_report(tmp_path, groups[:100], name="report-100.json")

    body99 = _preview_ok(client, report99, trash, groupIds=list(range(1, 100)))
    assert body99["groupCount"] == 99
    assert len(body99["planToken"]["groups"]) == 99
    assert body99["planId"]

    body100 = _preview_ok(
        client, report100, trash, groupIds=list(range(1, 101)), verifyContent=False
    )
    assert body100["groupCount"] == 100
    assert body100["requiresConfirmation"] is True
    assert len(body100["planToken"]["groups"]) == 100
    assert body100["planExpiresInSeconds"] == 1800

    # ``items`` 与 ``groupIds`` 是两段独立的参数校验，100 组的 items 入口
    # 也必须合法（契约只规定「超过 100 组」才拒绝）。
    by_items = _preview_ok(
        client,
        report100,
        trash,
        items=[{"groupId": index} for index in range(1, 101)],
        verifyContent=False,
    )
    assert by_items["groupCount"] == 100
    assert len(by_items["planToken"]["groups"]) == 100

    refused = _apply(client, body100, confirm=False)
    detail = _assert_error(refused, 409, "preview_required")
    assert detail["current"]["confirmRequired"] is True
    _assert_plan_preserved(client, body100, trash)

    started = _apply(client, body100)
    assert started.status_code == 200, started.text
    task = _wait(client, started.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["movedFiles"] == 100
    assert task["processedGroups"] == task["totalGroups"] == 100


def test_preview_rejects_101_groups_through_every_selection_shape(tmp_path, client):
    """101 组在三种入口都必须被 ``batch_limit_exceeded`` 拒绝。

    ``groupIds`` / ``items`` 在参数校验层拦；不传选择时整份报告都会进计划，
    必须由签发前的 ``build_plan_token`` 兜住。
    """
    root = tmp_path / "many"
    root.mkdir()
    groups = [_pair(root, index) for index in range(101)]
    report = write_report(tmp_path, groups, name="report-101.json")
    trash = tmp_path / "trash"

    for extra in (
        {"groupIds": list(range(1, 102))},
        {"items": [{"groupId": index} for index in range(1, 102)]},
    ):
        response = _preview(client, report, trash, **extra)
        _assert_error(response, 422, "batch_limit_exceeded")

    unselected = _preview(client, report, trash)
    detail = _assert_error(unselected, 422, "batch_limit_exceeded")
    assert detail["current"] == {"groups": 101, "limit": 100}

    # 证明 >100 的拒绝发生在参数校验层，而不是「恰好 101 组的报告」让下游
    # build_plan_token 兜住：只有 2 组的报告 + 101 个选择也必须 422。
    # 否则删掉 _selection 的上限检查后，这条路径会一路走到 200。
    small_report = write_report(tmp_path, groups[:2], name="report-2groups.json")
    for extra in (
        {"groupIds": list(range(1, 102))},
        {"items": [{"groupId": index} for index in range(1, 102)]},
    ):
        response = _preview(client, small_report, trash, **extra)
        _assert_error(response, 422, "batch_limit_exceeded")

    _assert_no_plan_side_effects(client, trash)
    assert not Path(str(report) + ".state.json").exists()


def test_preview_rejects_token_path_overflow_at_signing(tmp_path, client, monkeypatch):
    """``MAX_TOKEN_PATHS`` 超限必须在签发前报 ``batch_limit_exceeded``。

    留给 ``PlanToken.create`` 会抛成 ``plan_changed``（「请重新预览」），而
    重新预览会以同样方式失败，用户陷入死循环。真实上限是 50000 条路径；
    生成 5 万个文件不适合放进回归，这里把上限降到 3/4，用真实小批次走
    同一段签发逻辑。
    """
    from dupfind.contracts import MAX_TOKEN_PATHS

    assert MAX_TOKEN_PATHS == 50_000
    root = tmp_path / "paths"
    root.mkdir()
    report = write_report(tmp_path, [_pair(root, 0), _pair(root, 1)], name="paths.json")
    trash = tmp_path / "trash"

    monkeypatch.setattr("dupfind.web.plan.MAX_TOKEN_PATHS", 3)
    over = _preview(client, report, trash)
    detail = _assert_error(over, 422, "batch_limit_exceeded")
    assert detail["current"] == {"paths": 4, "limit": 3}
    _assert_no_plan_side_effects(client, trash)

    monkeypatch.setattr("dupfind.web.plan.MAX_TOKEN_PATHS", 4)
    at_limit = _preview_ok(client, report, trash)
    assert at_limit["planToken"] is not None


# ---------------------------------------------------------------------------
# 2. 报告指纹：内容 / 大小 / mtime / 24h / partial
# ---------------------------------------------------------------------------


def test_apply_rejects_same_size_same_mtime_content_change(tmp_path, client, data):
    """同 size、同 mtime、不同内容：必须由 sha256 兜底。

    只比 ``size+mtimeNs`` 的实现会在这里放行，把用户预览后覆盖过的报告
    当成同一份计划执行。
    """
    from dupfind.web.report_snapshot import load_report_snapshot

    report = write_report(tmp_path, _standard_groups(data), name="report-sha.json")
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report, trash)
    token = _token(preview)

    before = report.stat()
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["scan"]["filesScanned"] = int(payload["scan"]["filesScanned"]) + 1
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    # 把 mtime 原样写回：模拟「保持 stat 不变的内容覆盖」
    os.utime(report, ns=(before.st_atime_ns, before.st_mtime_ns))

    after = report.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    fresh, _ = load_report_snapshot(report)
    assert fresh.fingerprint.size == token.report.size
    assert fresh.fingerprint.mtime_ns == token.report.mtime_ns
    assert fresh.fingerprint.sha256 != token.report.sha256, "sha256 没有覆盖到这次内容变化"

    response = _apply(client, preview)
    _assert_error(response, 409, "report_changed")
    _assert_plan_preserved(client, preview, trash)
    assert all(path.is_file() for group in _standard_groups(data) for path in group)


def test_apply_rejects_report_size_change(tmp_path, client, data):
    report = write_report(tmp_path, _standard_groups(data), name="report-size.json")
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report, trash)
    token = _token(preview)

    with report.open("ab") as handle:
        handle.write(b"\n")

    from dupfind.web.report_snapshot import load_report_snapshot

    fresh, _ = load_report_snapshot(report)
    assert fresh.fingerprint.size != token.report.size

    response = _apply(client, preview)
    _assert_error(response, 409, "report_changed")
    _assert_plan_preserved(client, preview, trash)
    assert all(path.is_file() for group in _standard_groups(data) for path in group)


def test_apply_rejects_mtime_only_change(tmp_path, client, data):
    report = write_report(tmp_path, _standard_groups(data), name="report-mtime.json")
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report, trash)
    token = _token(preview)

    before = report.stat()
    os.utime(report, ns=(before.st_atime_ns, before.st_mtime_ns + 100_000_000_000))

    from dupfind.web.report_snapshot import load_report_snapshot

    fresh, _ = load_report_snapshot(report)
    assert fresh.fingerprint.size == token.report.size
    assert fresh.fingerprint.sha256 == token.report.sha256
    assert fresh.fingerprint.mtime_ns != token.report.mtime_ns

    response = _apply(client, preview)
    _assert_error(response, 409, "report_changed")
    _assert_plan_preserved(client, preview, trash)


def test_apply_rejects_report_expired_between_preview_and_apply(
    tmp_path, client, data, monkeypatch
):
    """预览时还新鲜、执行时已过 24h：必须 ``report_expired``，不能移动。

    报告文件本身不变（指纹一致），只是评估时刻跨过 86400 秒边界。
    """
    # 留 100s 余量给真实时钟的预览（与 tests/test_web_disposal.py 的同类
    # 边界一致）；执行端用 +200s 的 aged loader 跨过 86400s。
    now = datetime.now(UTC)
    started_at = (now - timedelta(seconds=86300)).isoformat(timespec="seconds")
    report = write_report(
        tmp_path, _standard_groups(data), name="report-near-expiry.json", started_at=started_at
    )
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report, trash)

    import dupfind.web.server as server_module

    real_loader = server_module.load_report_snapshot
    aged_now = now + timedelta(seconds=200)

    def aged_loader(path, **kwargs):
        kwargs.pop("now", None)
        return real_loader(path, now=aged_now, **kwargs)

    monkeypatch.setattr(server_module, "load_report_snapshot", aged_loader)
    response = _apply(client, preview)
    _assert_error(response, 409, "report_expired")
    _assert_plan_preserved(client, preview, trash)
    assert all(path.is_file() for group in _standard_groups(data) for path in group)


def test_preview_rejects_partial_report(tmp_path, client, data):
    """partial 报告在预览阶段就拒绝：连令牌都不会签发，执行端无从开始。"""
    report = write_report(
        tmp_path, _standard_groups(data), name="report-partial.json", partial=True
    )
    trash = tmp_path / "trash"

    response = _preview(client, report, trash)
    _assert_error(response, 409, "report_partial")
    _assert_no_plan_side_effects(client, trash)

    view = client.get("/api/report", params={"path": str(report)}).json()
    capabilities = view["snapshot"]["capabilities"]
    assert capabilities["canApply"] is False
    assert capabilities["canPreview"] is False
    assert capabilities["reason"] == "report_partial"


def test_apply_rejects_partial_document_even_when_fingerprint_matches(
    tmp_path, client, data, monkeypatch
):
    """执行端的 partial 兜底：指纹一致也必须再查一次 ``document.partial``。

    正常路径下预览已经拒绝 partial，这个分支是防御性的（报告内容语义与
    指纹解耦时才会走到），但它是「执行端不回读请求体、只信服务端上下文」
    的最后一道保险。
    """
    report = write_report(tmp_path, _standard_groups(data), name="report-flip-partial.json")
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report, trash)

    import dupfind.web.server as server_module

    real_loader = server_module.load_report_snapshot

    def partial_loader(path, **kwargs):
        snapshot, document = real_loader(path, **kwargs)
        document.partial = True
        return snapshot, document

    monkeypatch.setattr(server_module, "load_report_snapshot", partial_loader)
    response = _apply(client, preview)
    _assert_error(response, 409, "report_partial")
    _assert_plan_preserved(client, preview, trash)


# ---------------------------------------------------------------------------
# 3. 混合批次与多隔离区
# ---------------------------------------------------------------------------


def test_mixed_batch_moves_only_legal_subset_and_matches_state(tmp_path, client, data):
    """同批执行：可移动 / 敏感路径 / 被占用 / 已忽略 / 双敏感 五种组。

    期望只有合法子集被移动：敏感路径必须留下（副本可移走），被占用文件
    移动失败并计入失败数，已忽略与双敏感组一个文件都不动。任务计数与
    ``<report>.state.json`` 的逐组回填必须与预览逐条对得上。
    """
    from dupfind.win32 import close_handle, open_exclusive

    trash = tmp_path / "trash"
    movable = [
        write_file(data / "docs" / "报告.pdf"),
        write_file(data / "docs" / "报告 - 副本.pdf"),
        write_file(data / "docs" / "报告 - 副本(2).pdf"),
    ]
    # 硬保护路径：C:\Windows 下的文件永远不可移动。这里只把它写进报告作为
    # keeper，不读取也不写入；删除的是用户目录里的副本。
    sensitive_keep = r"C:\Windows\System32\notepad.exe"
    sensitive_copy = write_file(data / "downloads" / "secret-copy.dat")
    locked = [
        write_file(data / "locked" / "lock-keep.bin"),
        write_file(data / "locked" / "lock-move.bin"),
        write_file(data / "locked" / "lock-open.bin"),
    ]
    ignored = [
        write_file(data / "ignored" / "ignore-a.bin"),
        write_file(data / "ignored" / "ignore-b.bin"),
    ]
    double_sensitive = [
        r"C:\Windows\System32\mspaint.exe",
        r"C:\Windows\System32\winver.exe",
    ]
    report = _write_custom_report(
        tmp_path,
        [
            [
                report_entry(path, file_id=f"0x{1:08X}{index:016X}")
                for index, path in enumerate(movable)
            ],
            [
                _virtual_entry(sensitive_keep, f"0x{2:08X}{0:016X}"),
                report_entry(sensitive_copy, file_id=f"0x{2:08X}{1:016X}"),
            ],
            [
                report_entry(path, file_id=f"0x{3:08X}{index:016X}")
                for index, path in enumerate(locked)
            ],
            [
                report_entry(path, file_id=f"0x{4:08X}{index:016X}")
                for index, path in enumerate(ignored)
            ],
            [
                _virtual_entry(path, f"0x{5:08X}{index:016X}")
                for index, path in enumerate(double_sensitive)
            ],
        ],
        "mixed.json",
    )

    marked = client.post(
        "/api/report/state",
        json={"reportPath": str(report), "groupId": 4, "state": "ignored"},
    )
    assert marked.status_code == 200, marked.text

    handle = open_exclusive(str(locked[2]))
    try:
        preview = _preview_ok(client, report, trash, verifyContent=False)
        rows = {row["groupId"]: row for row in preview["groups"]}
        assert preview["groupCount"] == 3
        assert preview["fileCount"] == 5
        assert preview["requiresConfirmation"] is False
        assert [item["groupId"] for item in preview["planToken"]["items"]] == [1, 2, 3]

        assert rows[1]["skipped"] is None and rows[1]["filesToMove"] == 2
        assert rows[2]["skipped"] is None
        assert rows[2]["keepPath"] == sensitive_keep
        assert {item["path"] for item in rows[2]["removals"]} == {str(sensitive_copy)}
        assert rows[2]["filesToMove"] == 1
        assert rows[3]["skipped"] is None and rows[3]["filesToMove"] == 2
        assert {item["path"] for item in rows[3]["removals"]} == {
            str(locked[1]),
            str(locked[2]),
        }
        assert rows[4]["skipped"] == "already_handled"
        assert rows[5]["skipped"] == "protected"

        started = _apply(client, preview)
        assert started.status_code == 200, started.text
        task = _wait(client, started.json()["id"])
    finally:
        close_handle(handle)

    # 任务返回值：移动 4 个、失败 1 个；失败的那个是独占占用的文件。
    assert task["state"] == "failed", task
    assert task["movedFiles"] == 4
    assert task["failedFiles"] == 1
    assert task["skippedFiles"] == 0
    assert task["error"] == "1 个文件移动失败"
    assert task["handledGroupIds"] == [1, 2]
    assert task["partialGroupIds"] == [3]
    assert task["movedFiles"] + task["failedFiles"] == preview["fileCount"]

    # 状态回填：逐组移动数与预览的 filesToMove 对得上。
    state_payload = json.loads(Path(str(report) + ".state.json").read_text(encoding="utf-8"))
    records = state_payload["groups"]
    assert records["1"]["state"] == "handled" and records["1"]["movedFiles"] == 2
    assert records["2"]["state"] == "handled" and records["2"]["movedFiles"] == 1
    assert records["3"]["state"] == "partial" and records["3"]["movedFiles"] == 1
    assert records["4"]["state"] == "ignored" and records["4"]["movedFiles"] == 0
    assert "5" not in records
    assert records["1"]["movedFiles"] == rows[1]["filesToMove"]
    assert records["2"]["movedFiles"] == rows[2]["filesToMove"]
    assert records["3"]["movedFiles"] + task["failedFiles"] == rows[3]["filesToMove"]
    assert sum(int(record["movedFiles"]) for record in records.values()) == task["movedFiles"]

    # 隔离区 manifest 与任务计数一致：4 个 completed、1 个 failed。
    manifest_path = next(trash.glob("manifest-*.json"))
    actions = json.loads(manifest_path.read_text(encoding="utf-8"))["actions"]
    completed = [action for action in actions if action["status"] == "completed"]
    failed = [action for action in actions if action["status"] == "failed"]
    assert len(completed) == 4
    assert len(failed) == 1
    assert failed[0]["src"] == str(locked[2])
    assert {action["src"] for action in completed} == {
        str(movable[1]),
        str(movable[2]),
        str(sensitive_copy),
        str(locked[1]),
    }

    # 视图与状态同源：已忽略、跳过、部分处置互不串味。
    view = client.get("/api/report", params={"path": str(report)}).json()
    states = {row["id"]: row["disposalState"] for row in view["groups"]}
    assert states == {1: "handled", 2: "handled", 3: "partial", 4: "ignored", 5: "pending"}

    # 磁盘：合法子集移动，其余原样。
    assert movable[0].is_file()
    assert not movable[1].exists() and not movable[2].exists()
    assert not sensitive_copy.exists()
    assert locked[0].is_file() and locked[2].is_file()
    assert not locked[1].exists()
    assert all(path.is_file() for path in ignored)
    assert task["movedBytes"] == SIZE * 4


def test_groups_split_across_trashes_flags_multi_trash_and_legacy_restore_refuses(
    tmp_path, client, report_path, data
):
    """不同组落在不同隔离区：预览必须给 multiTrash/involvedTrashes，
    旧 /api/restore 必须用 groups_missing_from_trash 拒绝「只还原一半」。

    提交 1896d6a 修的就是这个：单个 RestoreToken 只能绑定一个隔离区，照签
    会把另一区的组静默留在原地，任务却报「还原完成」。
    """
    trash_a = tmp_path / "trash-a"
    trash_b = tmp_path / "trash-b"

    first = _preview_ok(client, report_path, trash_a, groupIds=[1])
    started_first = _apply(client, first)
    assert started_first.status_code == 200, started_first.text
    task_first = _wait(client, started_first.json()["id"])
    assert task_first["state"] == "succeeded" and task_first["movedFiles"] == 2

    second = _preview_ok(client, report_path, trash_b, groupIds=[2])
    started_second = _apply(client, second)
    assert started_second.status_code == 200, started_second.text
    task_second = _wait(client, started_second.json()["id"])
    assert task_second["state"] == "succeeded" and task_second["movedFiles"] == 1

    preview = client.get("/api/restore/preview", params={"reportPath": str(report_path)})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["crossTrash"] is False
    assert body["multiTrash"] is True
    assert {os.path.normcase(path) for path in body["involvedTrashes"]} == {
        os.path.normcase(str(trash_a)),
        os.path.normcase(str(trash_b)),
    }
    assert body["totalFiles"] == 3
    assert body["restoreToken"] is None
    assert "多个隔离区" in body["restoreTokenError"]
    assert len(client.app.state.restores) == 0

    legacy = client.post(
        "/api/restore",
        json={
            "trash": str(trash_a),
            "reportPath": str(report_path),
            "groupIds": [1, 2],
            "dryRun": False,
        },
    )
    detail = _assert_error(legacy, 409, "restore_changed")
    assert detail["current"]["groupIds"] == [2]
    assert detail["current"]["trash"] == str(trash_a)

    # 精确性反证：只还原 B 里的组 2 能成功，说明拒绝不是一刀切。
    ok = client.post(
        "/api/restore",
        json={
            "trash": str(trash_b),
            "reportPath": str(report_path),
            "groupIds": [2],
            "dryRun": False,
        },
    )
    assert ok.status_code == 200, ok.text
    restored = _wait(client, ok.json()["id"])
    assert restored["state"] == "succeeded", restored
    assert restored["restoredFiles"] == 1
    assert (data / "pics" / "照片 - 副本.zip").is_file()


# ---------------------------------------------------------------------------
# 4. 令牌篡改：全部 plan_changed，绝不放行
# ---------------------------------------------------------------------------


def test_apply_rejects_forged_keeper_even_with_valid_digest(tmp_path, client, report_path):
    """改 keeper 并重算 digest：payload 必须与服务端保存的那一份逐字段相同。"""
    from dupfind.contracts import PlanGroup, PlanItem

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    base = _token(preview)
    target = base.groups[0]
    new_keep = target.removals[0]
    removals = tuple(
        path for path in (*target.keep_paths, *target.removals) if path != new_keep
    )
    groups = tuple(
        PlanGroup(group.group_id, (new_keep,), removals, None)
        if group.group_id == target.group_id
        else group
        for group in base.groups
    )
    items = tuple(
        PlanItem(item.group_id, new_keep)
        if item.group_id == target.group_id
        else item
        for item in base.items
    )
    forged = _forge(base, items=items, groups=groups)

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": forged.to_dict(), "confirm": True},
    )
    _assert_error(response, 409, "plan_changed")
    _assert_plan_preserved(client, preview, trash)

    # 失败不消耗计划：原令牌仍能正常执行。
    started = _apply(client, preview)
    assert started.status_code == 200, started.text
    task = _wait(client, started.json()["id"])
    assert task["state"] == "succeeded" and task["movedFiles"] == 3


def test_apply_rejects_forged_removals_even_with_valid_digest(tmp_path, client, report_path):
    from dupfind.contracts import PlanGroup

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    base = _token(preview)
    target = base.groups[0]
    assert len(target.removals) >= 2
    groups = tuple(
        PlanGroup(group.group_id, group.keep_paths, group.removals[:-1], None)
        if group.group_id == target.group_id
        else group
        for group in base.groups
    )
    forged = _forge(base, groups=groups)

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": forged.to_dict(), "confirm": True},
    )
    _assert_error(response, 409, "plan_changed")
    _assert_plan_preserved(client, preview, trash)


def test_apply_rejects_case_variant_even_with_valid_digest(tmp_path, client, report_path):
    """仅改大小写也会让令牌摘要变化；即使重算 digest 也不是预览那一份。"""
    from dupfind.contracts import PlanGroup

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    base = _token(preview)
    target = base.groups[0]
    original = target.removals[0]
    variant = original[0].lower() + original[1:]
    assert variant != original
    removals = tuple(variant if path == original else path for path in target.removals)
    groups = tuple(
        PlanGroup(group.group_id, group.keep_paths, removals, None)
        if group.group_id == target.group_id
        else group
        for group in base.groups
    )
    forged = _forge(base, groups=groups)

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": forged.to_dict(), "confirm": True},
    )
    _assert_error(response, 409, "plan_changed")
    _assert_plan_preserved(client, preview, trash)


def test_apply_rejects_parent_traversal_path(tmp_path, client, report_path):
    """令牌里塞 ``..`` 段：契约路径规则先拒绝，HTTP 统一成 plan_changed。"""
    from dupfind.contracts import ContractError, ErrorCode, PlanGroup

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    raw = json.loads(json.dumps(preview["planToken"]))
    original = raw["groups"][0]["removals"][0]
    bad_path = ntpath.dirname(original) + r"\..\escape.bin"

    wire_group = dict(raw["groups"][0])
    wire_group["removals"] = [bad_path]
    with pytest.raises(ContractError) as caught:
        PlanGroup.from_dict(wire_group)
    assert caught.value.code is ErrorCode.PLAN_CHANGED
    assert ".." in caught.value.message

    raw["groups"][0]["removals"] = [bad_path]
    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": raw, "confirm": True},
    )
    _assert_error(response, 409, "plan_changed")
    _assert_plan_preserved(client, preview, trash)


def test_apply_rejects_cross_report_token_reuse(tmp_path, client):
    """A 的 planId + B 的 planToken：令牌必须与服务端预置上下文全等。"""
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    report_a = write_report(
        tmp_path,
        [[write_file(first_dir / "x.bin"), write_file(first_dir / "x-copy.bin")]],
        name="report-a.json",
    )
    report_b = write_report(
        tmp_path,
        [[write_file(second_dir / "y.bin"), write_file(second_dir / "y-copy.bin")]],
        name="report-b.json",
    )
    trash_a = tmp_path / "trash-a"
    trash_b = tmp_path / "trash-b"
    preview_a = _preview_ok(client, report_a, trash_a)
    preview_b = _preview_ok(client, report_b, trash_b)

    response = client.post(
        "/api/apply",
        json={
            "planId": preview_a["planId"],
            "planToken": preview_b["planToken"],
            "confirm": True,
        },
    )
    _assert_error(response, 409, "plan_changed")
    assert not trash_a.exists() and not trash_b.exists()
    assert client.app.state.plans.get(preview_a["planId"]) is not None
    assert client.app.state.plans.get(preview_b["planId"]) is not None
    assert (first_dir / "x-copy.bin").is_file()
    assert (second_dir / "y-copy.bin").is_file()


def test_apply_rejects_duplicate_path_token(tmp_path, client, report_path):
    """同一路径出现在两个组：契约层拒绝，HTTP 仍是 plan_changed。"""
    from dupfind.contracts import ContractError, ErrorCode, PlanGroup, PlanToken

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    base = _token(preview)
    first, second = base.groups
    duplicate = first.removals[0]

    with pytest.raises(ContractError) as caught:
        _forge(
            base,
            groups=(first, PlanGroup(second.group_id, second.keep_paths, (duplicate,), None)),
        )
    assert caught.value.code is ErrorCode.PLAN_CHANGED
    assert "同一路径" in caught.value.message

    raw = json.loads(json.dumps(preview["planToken"]))
    raw["groups"][1]["removals"] = [duplicate]
    with pytest.raises(ContractError) as caught:
        PlanToken.from_dict(raw)
    assert caught.value.code is ErrorCode.PLAN_CHANGED
    assert "同一路径" in caught.value.message

    response = client.post(
        "/api/apply",
        json={"planId": preview["planId"], "planToken": raw, "confirm": True},
    )
    _assert_error(response, 409, "plan_changed")
    _assert_plan_preserved(client, preview, trash)


# ---------------------------------------------------------------------------
# 5. 一次性：顺序重放与并发双击
# ---------------------------------------------------------------------------


def test_plan_token_cannot_be_replayed(tmp_path, client, report_path):
    """同一份计划顺序执行两次：第二次必须失败，磁盘只移动过一次。"""
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)

    first = _apply(client, preview)
    assert first.status_code == 200, first.text
    task = _wait(client, first.json()["id"])
    assert task["state"] == "succeeded" and task["movedFiles"] == 3

    replay = _apply(client, preview)
    _assert_error(replay, 409, "preview_required")

    manifests = list(trash.glob("manifest-*.json"))
    assert len(manifests) == 1
    actions = json.loads(manifests[0].read_text(encoding="utf-8"))["actions"]
    assert sum(action["status"] == "completed" for action in actions) == 3


def test_eight_concurrent_double_clicks_only_one_succeeds(tmp_path, client, report_path):
    """8 路并发同一个计划：``claim`` 原子作废，只有一个请求能起任务。"""
    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    payload = {
        "planId": preview["planId"],
        "planToken": preview["planToken"],
        "confirm": True,
    }
    barrier = threading.Barrier(8)

    def call():
        barrier.wait(timeout=15)
        return client.post("/api/apply", json=payload)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(call) for _ in range(8)]
        responses = [future.result(timeout=30) for future in futures]

    successes = [response for response in responses if response.status_code == 200]
    assert len(successes) == 1, [
        (response.status_code, response.text) for response in responses
    ]
    failures = [response for response in responses if response.status_code != 200]
    assert len(failures) == 7
    for response in failures:
        assert response.status_code == 409, response.text
        # 输家要么发现计划已被 claim 走（preview_required/plan_changed），
        # 要么先撞上赢家持有的隔离区锁（trash_busy）；都是契约内拒绝，
        # 关键不变量是绝不出现第二个 200。
        assert response.json()["detail"]["code"] in {
            "preview_required",
            "plan_changed",
            "trash_busy",
        }

    task = _wait(client, successes[0].json()["id"])
    assert task["state"] == "succeeded" and task["movedFiles"] == 3

    # claim 必须在锁内取出并删除：赛后计划不得残留，重放必须 preview_required。
    # 若 claim 退化成 get+drop，输家会先拿到计划、再在抢隔离区锁时 trash_busy，
    # server 会把计划 restore 回去——上面的「恰好一个 200」仍然成立，只有这两条
    # 断言能抓住这种非原子 claim。
    assert client.app.state.plans.get(preview["planId"]) is None
    replay = _apply(client, preview)
    _assert_error(replay, 409, "preview_required")

    manifests = list(trash.glob("manifest-*.json"))
    assert len(manifests) == 1
    actions = json.loads(manifests[0].read_text(encoding="utf-8"))["actions"]
    completed = [action for action in actions if action["status"] == "completed"]
    assert len(completed) == 3
    assert len({action["src"] for action in completed}) == 3, "同一文件被移动了两次"


# ---------------------------------------------------------------------------
# 6. coverage 与执行门禁
# ---------------------------------------------------------------------------


def test_preview_rejects_corrupt_coverage_with_report_invalid(tmp_path, client, data):
    """coverage 七分区和 != sameSizeFiles：报告非法（422 report_invalid）。"""
    groups = _standard_groups(data)
    corrupt = {
        "sameSizeFiles": 5,
        "nameFilteredOut": 0,
        "sampleOnly": 0,
        "contentCompared": 0,
        "contentCompareFailed": 0,
        "shared": 0,
        "hashSkipped": 0,
        "unprocessed": 0,
    }
    report = write_report(tmp_path, groups, name="bad-coverage.json", coverage=corrupt)
    trash = tmp_path / "trash"

    response = _preview(client, report, trash)
    _assert_error(response, 422, "report_invalid")
    _assert_no_plan_side_effects(client, trash)

    good = dict(corrupt, contentCompared=5)
    good_report = write_report(tmp_path, groups, name="good-coverage.json", coverage=good)
    body = _preview_ok(client, good_report, trash)
    assert body["planToken"] is not None
    view = client.get("/api/report", params={"path": str(good_report)}).json()
    assert view["coverage"] == good


def test_missing_coverage_old_report_stays_readable_per_contract(
    tmp_path, client, report_path
):
    """旧报告缺 ``scan.coverage``：按契约 §12 仍可读、仍可执行。

    **与任务口述的差异**：M4-T1 任务写「缺 coverage 的旧报告不能执行」，但
    ``docs/contracts-v0.2.md`` §12 只要求「显示『旧结果没有覆盖记录』，绝不
    补 0」，§10 也没有「coverage 缺失」错误码；实现（``report.py`` 的
    ``_parse_coverage`` 返回 None、``apply.py`` 不检查 coverage）与该契约
    一致。为不让测试替一个不存在的契约要求背书，这里断言契约口径的实际
    行为，并把差异列进交付说明。

    这条用例也确认 coverage 缺失不会被悄悄补成 0（那会让覆盖账假装完整），
    且执行链路对旧报告不做额外拦截。
    """
    view = client.get("/api/report", params={"path": str(report_path)}).json()
    assert view["coverage"] is None
    capabilities = view["snapshot"]["capabilities"]
    assert capabilities["canApply"] is True
    assert capabilities["reason"] is None

    trash = tmp_path / "trash"
    preview = _preview_ok(client, report_path, trash)
    assert preview["planToken"] is not None
    started = _apply(client, preview)
    assert started.status_code == 200, started.text
    task = _wait(client, started.json()["id"])
    assert task["state"] == "succeeded"
    assert task["movedFiles"] == 3
    assert Path(str(report_path) + ".state.json").is_file()
