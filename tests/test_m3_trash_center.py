"""M3-S6：隔离区中心、清空预览、还原令牌与锁内复核。

这些用例走真实文件系统：令牌签发/复核、锁内重算、清空都依赖真实的
manifest、marker 与 payload，mock 掉就测不到「预览后隔离区变了」的语义。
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
    from web_fixtures import make_app

    return web_client(make_app(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path: Path):
    """默认隔离区钉到 tmp_path，不去只读探测宿主 ``<盘符>:\\_dupfind_trash``。

    目录名保留 ``_dupfind_trash`` 后缀，因为有用例断言后端派生的路径以它结尾。
    """
    target = str(tmp_path / "_dupfind_trash")
    monkeypatch.setattr("dupfind.web.disposal.default_trash_for", lambda root: target)
    monkeypatch.setattr("dupfind.web.server.default_trash_for", lambda root: target)
    monkeypatch.setattr("dupfind.report_state._default_trash", lambda root: target)


def _wait(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/disposal/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("任务超时未结束")


def _apply_all(client, report_path: Path, trash: Path) -> None:
    preview = client.post(
        "/api/apply/preview",
        json={"reportPath": str(report_path), "keep": "shortest", "trash": str(trash)},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    started = client.post(
        "/api/apply",
        json={"planId": body["planId"], "planToken": body["planToken"], "confirm": True},
    )
    assert started.status_code == 200, started.text
    assert _wait(client, started.json()["id"])["state"] == "succeeded"


def _restore_preview(client, report_path: Path, trash: Path, **extra):
    params = {"reportPath": str(report_path), "trash": str(trash)}
    params.update(extra)
    return client.get("/api/restore/preview", params=params)


# ---------------------------------------------------------------------------
# 隔离区中心
# ---------------------------------------------------------------------------


def test_trash_center_reports_counts_batches_and_fingerprint(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = client.get("/api/trash", params={"trash": str(trash)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["exists"] is True
    assert body["fileCount"] == 3
    assert body["manifestCount"] == 1
    assert body["reclaimableBytes"] > 0
    assert body["bytes"] == body["reclaimableBytes"], "没有外部硬链接时两者相等"
    assert body["batches"][0]["actions"] == 3
    assert body["batches"][0]["journalOnly"] is False
    # 契约：mtimeNs 一律十进制字符串（超过 2^53 的纳秒进浏览器会丢位）
    assert isinstance(body["batches"][0]["mtimeNs"], str)
    assert body["batches"][0]["mtimeNs"].isdigit()
    assert body["fingerprint"]["kind"] == "trash_fingerprint"
    assert body["fingerprintError"] is None


def test_trash_center_derives_default_trash_from_report(client, report_path):
    response = client.get("/api/trash", params={"reportPath": str(report_path)})
    assert response.status_code == 200, response.text
    assert response.json()["trash"].endswith("_dupfind_trash")


def test_trash_center_rejects_non_trash_directory(client, tmp_path):
    innocent = tmp_path / "照片"
    innocent.mkdir()
    write_file(innocent / "a.jpg")
    body = client.get("/api/trash", params={"trash": str(innocent)}).json()
    assert body["reason"] == "trash_invalid"
    assert body["fileCount"] == 0


def test_trash_center_requires_a_target(client):
    response = client.get("/api/trash")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "trash_invalid"


# ---------------------------------------------------------------------------
# 清空预览
# ---------------------------------------------------------------------------


def test_empty_preview_reports_unregistered_files(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    orphan = trash / "C" / "orphan.bin"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"z" * SIZE)

    response = client.get("/api/empty/preview", params={"trash": str(trash)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fileCount"] == 4
    assert body["unregisteredFiles"] == 1
    assert body["unregisteredBytes"] == SIZE
    assert body["manifestCount"] == 1
    assert body["truncated"] is False
    assert body["fingerprint"]["truncated"] is False
    assert len(body["sample"]) == 4


def test_empty_preview_is_read_only(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    before = sorted(str(path) for path in trash.rglob("*"))
    client.get("/api/empty/preview", params={"trash": str(trash)})
    assert sorted(str(path) for path in trash.rglob("*")) == before


def test_empty_preview_missing_trash(client, tmp_path):
    response = client.get("/api/empty/preview", params={"trash": str(tmp_path / "nope")})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "trash_invalid"


# ---------------------------------------------------------------------------
# 清空：锁内复核
# ---------------------------------------------------------------------------


def test_empty_rejects_fingerprint_mismatch_before_deleting(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    preview = client.get("/api/empty/preview", params={"trash": str(trash)}).json()

    # 预览之后又移入一个文件：指纹必须变化，清空被拒，磁盘零变化。
    # 隔离区布局是 <trash>/<盘符>/<原路径>，盘符取实际临时目录所在盘，
    # 不能写死 "C"（在 F: 盘跑测试会直接 FileNotFoundError）。
    late = trash / tmp_path.drive[:1].upper() / "late.bin"
    late.write_bytes(b"q" * SIZE)
    before = sorted(str(path) for path in trash.rglob("*"))

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": preview["fingerprint"]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_changed"
    assert sorted(str(path) for path in trash.rglob("*")) == before


def test_empty_with_matching_fingerprint_succeeds(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    preview = client.get("/api/empty/preview", params={"trash": str(trash)}).json()

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": preview["fingerprint"]},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["emptiedFiles"] == 3
    assert not any(path.is_file() for path in trash.rglob("*") if path.suffix != ".json")


def test_empty_requires_confirm_with_contract_body(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    response = client.post("/api/empty", json={"trash": str(trash)})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "preview_required"
    assert any(path.is_file() for path in trash.rglob("*.pdf"))


# ---------------------------------------------------------------------------
# 还原令牌
# ---------------------------------------------------------------------------


def test_restore_preview_issues_token(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    body = _restore_preview(client, report_path, trash).json()
    assert body["restoreId"]
    token = body["restoreToken"]
    assert token["kind"] == "restore_token"
    assert token["trash"]["kind"] == "trash_fingerprint"
    assert token["onConflict"] == "skip"
    assert token["effectiveGroupIds"] == [1, 2]
    assert len(token["manifestSignature"]) == 64
    assert body["restoreTokenError"] is None
    assert body["restoreExpiresInSeconds"] == 1800


def test_restore_with_token_restores_selected_group(client, report_path, data, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    assert body["restoreToken"] is not None

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "restoreId": body["restoreId"],
            "restoreToken": body["restoreToken"],
        },
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 2
    assert (data / "docs" / "报告 - 副本.pdf").is_file()
    assert not (data / "pics" / "照片 - 副本.zip").exists(), "未选中的组不能被还原"


def test_restore_token_rejects_changed_trash(client, report_path, data, tmp_path):
    """预览之后还原记录被改写 → 锁内复核失败，文件一个都不动。

    契约 §6.2：还原只比较隔离区身份（path + marker + truncated）与本次选中
    manifest 的签名；manifest 的 size/mtime 变化即签名变化。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()

    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["actions"] = payload["actions"][:-1]
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.utime(manifest, (1_700_000_000, 1_700_000_000))

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": body["restoreToken"]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "restore_changed"
    assert not (data / "docs" / "报告 - 副本.pdf").exists(), "复核失败不得移动任何文件"


def test_restore_token_survives_unrelated_payload_change(client, report_path, data, tmp_path):
    """无关批次新增文件不应阻止恢复已选批次（契约 §6.2 第 3 条）。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash, groupIds=[1]).json()

    (trash / data.drive[:1].upper() / "unrelated.bin").write_bytes(b"u" * SIZE)

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": body["restoreToken"]},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert (data / "docs" / "报告 - 副本.pdf").is_file()


def test_restore_token_rejects_missing_preview(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()
    client.app.state.restores.clear()

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": body["restoreToken"]},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "preview_required"


def test_restore_token_not_consumed_by_failed_checks(client, report_path, data, tmp_path):
    """校验失败（这里：隔离区在预览后被动过）不消耗令牌，用户不必重新预览。

    与 /api/apply 同一套语义：``claim`` 只在全部取锁前校验通过后才原子作废。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["actions"] = payload["actions"][:-1]
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    request = {
        "trash": str(trash),
        "restoreId": body["restoreId"],
        "restoreToken": body["restoreToken"],
    }
    first = client.post("/api/restore", json=request)
    assert first.status_code == 409
    assert first.json()["detail"]["code"] == "restore_changed"
    # 令牌仍在：校验失败不消耗预览
    assert client.app.state.restores.get(body["restoreId"]) is not None
    assert not (data / "docs" / "报告 - 副本.pdf").exists(), "复核失败不得移动任何文件"

    # 再试一次仍是同一个错误，而不是「预览已过期」
    second = client.post("/api/restore", json=request)
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "restore_changed"


def test_restore_token_rejects_tampered_token(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()
    token = json.loads(json.dumps(body["restoreToken"]))
    token["onConflict"] = "rename"

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": token},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] in ("restore_changed", "preview_required")


def test_restore_token_is_single_use(client, report_path, tmp_path):
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()
    payload = {"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": body["restoreToken"]}

    first = client.post("/api/restore", json=payload)
    assert first.status_code == 200, first.text
    _wait(client, first.json()["id"])
    replay = client.post("/api/restore", json=payload)
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "preview_required"


def test_restore_preview_marks_truncated_when_state_backfill_truncated(
    client, report_path, tmp_path, monkeypatch
):
    """状态回填被截断时预览必须标记 truncated：仍有更早批次没被看到。"""
    import dupfind.report_state as state_module

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    monkeypatch.setattr(state_module, "MANIFEST_SCAN_LIMIT", 1)
    # 造第二份属于同报告的 manifest，让回填必然被截断
    source = next(trash.glob("manifest-*.json"))
    (trash / "manifest-20260101-000001.json").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    body = _restore_preview(client, report_path, trash).json()
    assert body["truncated"] is True
    assert body["restoreToken"] is None
    assert body["restoreTokenError"]


def test_restore_token_refuses_cross_trash_group(client, report_path, data, tmp_path):
    """跨隔离区的组不能签单个令牌：照签会在执行时只还原一半。"""
    from dupfind.contracts import ContractError
    from dupfind.report import load_report
    from dupfind.web.disposal import build_restore_token
    from dupfind.web.report_snapshot import snapshot_report

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()

    # 直接验证签发层：预览标了跨区就拒绝，不能只靠前端自觉禁用按钮
    preview = dict(body)
    preview["crossTrash"] = True
    preview["crossTrashGroupIds"] = [1]

    document = load_report(report_path)
    snapshot = snapshot_report(report_path, scan_started_at=document.raw_scan.get("startedAt"))
    with pytest.raises(ContractError) as caught:
        build_restore_token(
            document,
            preview,
            on_conflict="skip",
            group_ids=body["groupIds"],
            report_fingerprint=snapshot.fingerprint,
        )
    assert "多个隔离区" in caught.value.message


def test_restore_token_requires_marker(client, report_path, tmp_path):
    """无 marker 的隔离区（旧版）不能签发还原令牌：先 CLI --adopt。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    (trash / ".dupfind-trash.json").unlink()

    body = _restore_preview(client, report_path, trash).json()
    assert body["trashFingerprint"] is None
    assert "--adopt" in (body["trashFingerprintError"] or "")
    assert body["restoreToken"] is None


def test_restore_preview_is_idempotent_by_token_digest(client, report_path, tmp_path):
    """同一份预览重复请求覆盖同一条记录，不会把别的预览挤掉。

    ``GET /api/restore/preview`` 会写入进程内存储；跨站 GET 也能触发它
    （门禁只拦 mutation）。若每次新增一条，32 条容量很快被同一份预览刷满。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    first = _restore_preview(client, report_path, trash).json()
    second = _restore_preview(client, report_path, trash).json()
    assert first["restoreId"] == second["restoreId"]
    assert len(client.app.state.restores) == 1


def test_restore_refuses_groups_spread_across_trashes(client, report_path, data, tmp_path):
    """不同组分别落在不同隔离区：不能签单个令牌（否则只还原一个区却报成功）。"""
    from dupfind.web.disposal import build_restore_token
    from dupfind.contracts import ContractError
    from dupfind.report import load_report
    from dupfind.web.report_snapshot import snapshot_report

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash).json()

    preview = dict(body)
    preview["multiTrash"] = True
    preview["involvedTrashes"] = [str(trash), str(tmp_path / "trash2")]

    document = load_report(report_path)
    snapshot = snapshot_report(report_path, scan_started_at=document.raw_scan.get("startedAt"))
    with pytest.raises(ContractError) as caught:
        build_restore_token(
            document,
            preview,
            on_conflict="skip",
            group_ids=body["groupIds"],
            report_fingerprint=snapshot.fingerprint,
        )
    assert "多个隔离区" in caught.value.message


def test_legacy_restore_rejects_group_missing_from_trash(client, report_path, data, tmp_path):
    """旧脚本传 {trash, groupIds} 时，组必须真的在该隔离区里有记录。"""
    from dupfind.web.disposal import groups_missing_from_trash
    from dupfind.report import load_report

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    document = load_report(report_path)

    assert groups_missing_from_trash(document, str(trash), [1, 2]) == []
    empty = tmp_path / "empty_trash"
    empty.mkdir()
    assert groups_missing_from_trash(document, str(empty), [1, 2]) == [1, 2]


def test_empty_purge_requires_matching_keep_manifests(client, report_path, tmp_path):
    """清空指纹必须绑定 keepManifests：预览说保留就不能 purge，反之亦然。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    kept = client.get("/api/empty/preview", params={"trash": str(trash)}).json()
    assert kept["keepManifests"] is True
    refused = client.post(
        "/api/empty",
        json={
            "trash": str(trash),
            "confirm": True,
            "purgeManifests": True,
            "fingerprint": kept["fingerprint"],
        },
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "trash_changed"
    assert next(trash.glob("manifest-*.json")).is_file(), "预览说保留，manifest 不能被删"

    purged = client.get(
        "/api/empty/preview", params={"trash": str(trash), "keepManifests": False}
    ).json()
    assert purged["fingerprint"]["keepManifests"] is False
    accepted = client.post(
        "/api/empty",
        json={
            "trash": str(trash),
            "confirm": True,
            "purgeManifests": True,
            "fingerprint": purged["fingerprint"],
        },
    )
    assert accepted.status_code == 200, accepted.text
    task = _wait(client, accepted.json()["id"])
    assert task["state"] == "succeeded"
    assert not list(trash.glob("manifest-*.json"))


# ---------------------------------------------------------------------------
# 预览令牌：safe 组子集、冲突「保留两者」令牌、只有冲突文件的批次
# ---------------------------------------------------------------------------


def test_restore_token_covers_only_safe_groups(client, report_path, data, tmp_path):
    """unsafe 组不能签进令牌：带上它执行端会整批拒绝，而预览本就排除了它。

    签名也必须按 safe 组集合计算，否则执行端锁内重算永远对不上。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifest = next(trash.glob("manifest-*.json"))
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    for action in payload["actions"]:
        if action["groupId"] == 1:
            action["src"] = str(tmp_path / "outside" / "moved.pdf")
            break
    manifest.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    body = _restore_preview(client, report_path, trash).json()
    assert body["unsafeGroupIds"] == [1]
    assert body["groupIds"] == [1, 2]
    assert body["restoreToken"] is not None, body.get("restoreTokenError")
    assert body["restoreToken"]["effectiveGroupIds"] == [2]

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": body["restoreToken"]},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 1
    assert (data / "pics" / "照片 - 副本.zip").is_file()
    assert not (data / "docs" / "报告 - 副本.pdf").exists(), "unsafe 组不能被还原"


def test_restore_preview_issues_rename_token_alongside_skip(
    client, report_path, data, tmp_path
):
    """默认 skip 预览遇到冲突文件时附带 rename 令牌：切换策略不必二次预览。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    conflict = write_file(data / "docs" / "报告 - 副本.pdf", size=100)

    body = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    assert body["restoreToken"]["onConflict"] == "skip"
    rename_token = body["restoreTokens"]["rename"]
    assert rename_token["onConflict"] == "rename"
    assert rename_token["effectiveGroupIds"] == body["restoreToken"]["effectiveGroupIds"]
    assert rename_token["digest"] != body["restoreToken"]["digest"]

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": rename_token["digest"], "restoreToken": rename_token},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert conflict.stat().st_size == 100, "rename 不能覆盖原文件"
    assert (data / "docs" / "报告 - 副本.restored-1.pdf").is_file()


def test_restore_preview_skips_rename_token_without_conflicts(
    client, report_path, tmp_path
):
    """没有冲突文件时不签 rename 令牌：不白白占存储，也不让前端误以为可改名。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    assert body["restoreToken"] is not None
    assert "rename" not in (body.get("restoreTokens") or {})


def test_restore_preview_conflict_only_batch_issues_token(
    client, report_path, data, tmp_path
):
    """整批都只有冲突文件时也要签令牌：默认 skip 下「将还原 0 个」但选
    「保留两者」仍可执行，不能因为 files/alreadyRestored 都为 0 而拒绝。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    for path in (
        data / "docs" / "报告 - 副本.pdf",
        data / "docs" / "报告 - 副本(2).pdf",
        data / "pics" / "照片 - 副本.zip",
    ):
        write_file(path, size=100)

    body = _restore_preview(client, report_path, trash).json()
    assert body["totalFiles"] == 0
    assert body["trashFingerprint"] is not None, body.get("trashFingerprintError")
    assert body["restoreToken"] is not None, body.get("restoreTokenError")
    rename_token = body["restoreTokens"]["rename"]

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": rename_token["digest"], "restoreToken": rename_token},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 3
    assert task["failedFiles"] == 0


def test_restore_preview_duplicate_with_conflicts_stays_idempotent(
    client, report_path, data, tmp_path
):
    """同一份预览重复请求（含 rename 变体）覆盖同两条记录，不越积越多。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    write_file(data / "docs" / "报告 - 副本.pdf", size=100)

    first = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    second = _restore_preview(client, report_path, trash, groupIds=[1]).json()
    assert first["restoreId"] == second["restoreId"]
    assert first["restoreTokens"]["rename"]["digest"] == second["restoreTokens"]["rename"]["digest"]
    assert len(client.app.state.restores) == 2
