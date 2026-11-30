"""还原端点的负向用例：预览拒绝、令牌路径与 legacy 无令牌路径。

覆盖两类入口：

* ``GET /api/restore/preview``：报告/参数/组号/隔离区路径的拒绝分支，
  以及无法签发令牌时的 ``restoreToken`` / ``restoreTokenError`` 语义；
* ``POST /api/restore``：预览令牌路径（锁内复核）与旧的无令牌路径
  （字符串错误体，保留给旧脚本）。

所有用例走真实文件系统与真实报告：apply 会写 manifest、移动文件、同步
状态，只有真实跑一遍，才能验证「预览后隔离区/记录变化必须拒绝」。
错误码一律断言到 ``detail.code``（契约错误体）或契约层的具体字符串，
不只断言 4xx。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from report_fixtures import SIZE, write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

#: RestoreToken 里「本次预览覆盖的组」字段名。契约对象拒绝未知字段，
#: 测试必须按真实字段名读，不能按预览响应的 groupIds 猜。
TOKEN_GROUP_FIELD = "effectiveGroupIds"


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """两组合格的确认重复文件：组 1 三份、组 2 两份。"""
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


@pytest.fixture(autouse=True)
def _isolated_default_trash(monkeypatch, tmp_path: Path) -> None:
    """把「默认隔离区」钉在临时目录，避免宿主盘上历史隔离区污染候选列表。"""
    monkeypatch.setattr(
        "dupfind.web.disposal.default_trash_for",
        lambda root: str(tmp_path / "default-trash"),
    )


def _wait(client, task_id: str, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/disposal/{task_id}").json()
        if task["state"] != "running":
            return task
        time.sleep(0.05)
    raise AssertionError("处置任务超时未结束")


def _apply_all(client, report_path: Path, trash: Path) -> None:
    """真实处置两组（移入隔离区），为还原用例准备 manifest 与状态记录。"""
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


def _preview(
    client,
    report_path: Path | str,
    *,
    trash: Path | str | None = None,
    group_ids: list[int] | None = None,
    on_conflict: str | None = None,
):
    """发预览请求；groupIds 以重复查询参数传递，空串参数也能原样发出。"""
    params: list[tuple[str, str]] = [("reportPath", str(report_path))]
    if trash is not None:
        params.append(("trash", str(trash)))
    if on_conflict is not None:
        params.append(("onConflict", on_conflict))
    for group_id in group_ids or []:
        params.append(("groupIds", str(group_id)))
    return client.get("/api/restore/preview", params=params)


def _token_preview(client, report_path: Path, trash: Path, **kwargs) -> dict:
    """预览并确认签发了令牌；未签发时把 restoreTokenError 带进断言信息。"""
    body = _preview(client, report_path, trash=trash, **kwargs).json()
    assert body["restoreToken"] is not None, body.get("restoreTokenError")
    return body


def _post_token(client, trash: Path, body: dict, **extra):
    payload = {
        "trash": str(trash),
        "restoreId": body["restoreId"],
        "restoreToken": body["restoreToken"],
    }
    payload.update(extra)
    return client.post("/api/restore", json=payload)


def _token_ids(token: dict) -> list[int]:
    return token[TOKEN_GROUP_FIELD]


def _error_code(response) -> str:
    """取契约错误体里的机器码；字符串 detail（旧端点）在这里会直接失败。"""
    detail = response.json()["detail"]
    assert isinstance(detail, dict), f"应返回契约错误体，实际是字符串: {detail!r}"
    return detail["code"]


def _manifest_actions(trash: Path) -> list[dict]:
    manifest = next(trash.glob("manifest-*.json"))
    return json.loads(manifest.read_text(encoding="utf-8"))["actions"]


# ---------------------------------------------------------------------------
# GET /api/restore/preview：报告与参数形状
# ---------------------------------------------------------------------------


def test_restore_preview_requires_report_path(client):
    """缺少 reportPath：查询参数校验失败统一转成 config_invalid。"""
    response = client.get("/api/restore/preview")
    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    detail = response.json()["detail"]
    assert "reportPath" in detail["message"]
    assert detail["current"]["errors"][0]["loc"] == ["query", "reportPath"]


def test_restore_preview_rejects_missing_report(client, tmp_path: Path):
    """报告文件不存在：404 report_missing，而不是把「打不开」也归成格式错误。"""
    response = _preview(client, tmp_path / "nope.json")
    assert response.status_code == 404
    assert _error_code(response) == "report_missing"
    assert "nope.json" in response.json()["detail"]["message"]


def test_restore_preview_rejects_invalid_report_json(client, tmp_path: Path):
    """报告内容不是合法 JSON：422 report_invalid（格式分支，不是缺失分支）。"""
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    response = _preview(client, bad)
    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"


def test_restore_preview_rejects_empty_conflict_mode(client, report_path: Path):
    """onConflict 空串：端点枚举校验拒绝，current 里带回原值。"""
    response = _preview(client, report_path, on_conflict="")
    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    assert response.json()["detail"]["current"] == {"onConflict": ""}


def test_restore_preview_cannot_issue_overwrite_token(client, report_path: Path, tmp_path: Path):
    """onConflict=overwrite：预览接受（CLI 语义），但 Web 令牌层拒绝签发。

    契约 §6.1 明确 Web 只提供 skip/rename；这里必须返回 200 且
    restoreToken/restoreId 都为空，restoreTokenError 说明原因，不能悄悄
    签出一份 overwrite 令牌。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = _preview(client, report_path, trash=trash, on_conflict="overwrite")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["groupIds"] == [1, 2]
    assert body["restoreToken"] is None
    assert body["restoreTokenError"]
    assert "onConflict" in body["restoreTokenError"]
    assert "restoreId" not in body


def test_restore_preview_normalizes_uppercase_conflict_mode(
    client, report_path: Path, tmp_path: Path
):
    """大小写归一：onConflict=SKIP 被 lower 成 skip，按实现是合法值。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = _preview(client, report_path, trash=trash, on_conflict="SKIP")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restoreToken"] is not None
    assert body["restoreToken"]["onConflict"] == "skip"


def test_restore_preview_rejects_non_integer_group_id(client, report_path: Path):
    """groupIds=abc：查询参数不是整数，422 config_invalid。"""
    params = [("reportPath", str(report_path)), ("groupIds", "abc")]
    response = client.get("/api/restore/preview", params=params)
    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    message = response.json()["detail"]["message"]
    assert "groupIds" in message


def test_restore_preview_rejects_unknown_group_id(client, report_path: Path, tmp_path: Path):
    """组号不在当前报告里（跨报告/越界组号）：422 config_invalid。

    ``restore_target_groups`` 用报告组集合校验；不存在就拒绝，不能让
    groupIds 索引下游映射时抛 IndexError。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    response = _preview(client, report_path, trash=trash, group_ids=[999])
    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    assert "999" in response.json()["detail"]["message"]


def test_restore_preview_deduplicates_repeated_group_id(
    client, report_path: Path, tmp_path: Path
):
    """重复 groupIds：[1, 1] 按实现去重后签发令牌，而不是拒绝。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    params = [
        ("reportPath", str(report_path)),
        ("trash", str(trash)),
        ("groupIds", "1"),
        ("groupIds", "1"),
    ]
    response = client.get("/api/restore/preview", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["groupIds"] == [1]
    assert _token_ids(body["restoreToken"]) == [1]


def test_restore_preview_rejects_relative_trash(client, report_path: Path):
    """trash 相对路径：422 config_invalid（不能静默拼到进程 CWD 上）。"""
    response = _preview(client, report_path, trash=r"relative\trash")
    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    assert "绝对路径" in response.json()["detail"]["message"]


def test_restore_preview_rejects_stale_state_identity(
    client, report_path: Path, tmp_path: Path
):
    """状态文件属于另一份扫描（身份不匹配）：409，旧处置记录不能用来还原。

    既有用例改的是报告（重新扫描）；这里报告本身没变，是状态文件被旧身份
    污染 —— 同样必须 fail-closed。该分支保留旧行为：字符串 detail。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    state_path = Path(str(report_path) + ".state.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["identity"]["root"] = str(tmp_path / "another-root")
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    response = _preview(client, report_path, trash=trash)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert isinstance(detail, str), "身份不匹配沿用旧字符串错误体"
    assert "重新扫描" in detail


def test_restore_preview_without_disposable_groups_issues_no_token(
    client, report_path: Path, tmp_path: Path
):
    """没有任何可还原项：预览 200，但不签发令牌，也不报令牌错误。"""
    response = _preview(client, report_path, trash=tmp_path / "trash")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["groupIds"] == []
    assert body["groups"] == []
    assert body["restoreToken"] is None
    assert body["restoreTokenError"] is None
    assert body["trashFingerprint"] is None
    assert "restoreId" not in body


# ---------------------------------------------------------------------------
# POST /api/restore：legacy 无令牌路径
# ---------------------------------------------------------------------------


def test_legacy_restore_rejects_invalid_report_json(client, tmp_path: Path):
    """旧路径加载报告失败：422，detail 仍是字符串（不强制契约错误体）。"""
    trash = tmp_path / "trash"
    trash.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text("{bad json", encoding="utf-8")

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(bad), "groupIds": [1]},
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str), "legacy 路径保留字符串错误体"
    assert "报告" in detail


def test_legacy_restore_rejects_invalid_conflict(client, report_path: Path, tmp_path: Path):
    """旧路径 onConflict 非法：400（字符串），在碰报告/隔离区之前就拒绝。"""
    trash = tmp_path / "trash"
    trash.mkdir()

    response = client.post(
        "/api/restore",
        json={
            "trash": str(trash),
            "reportPath": str(report_path),
            "groupIds": [1],
            "onConflict": "bogus",
        },
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert "--on-conflict" in detail


def test_legacy_restore_empty_group_ids_is_noop(client, report_path: Path, data: Path, tmp_path: Path):
    """旧路径显式 groupIds=[]：合法但什么也不还原，任务成功且磁盘零变化。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    before = sorted(str(path) for path in trash.rglob("*"))

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "groupIds": [], "dryRun": False},
    )
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 0
    assert task["message"] == "没有可还原的动作"
    assert sorted(str(path) for path in trash.rglob("*")) == before
    assert not (data / "docs" / "报告 - 副本.pdf").exists()


def test_legacy_restore_rejects_rescanned_report(client, report_path: Path, tmp_path: Path):
    """报告被重新扫描后旧状态不再适用：409，旧脚本也不能拿旧记录还原。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["startedAt"] = "2000-01-01T00:00:00+08:00"
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "groupIds": [1]},
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert "重新扫描" in detail


def test_legacy_restore_rejects_group_missing_from_trash(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """组记录不在所选隔离区：取锁后、动文件前返回 restore_changed 契约错误。

    旧脚本可以只传 trash+groupIds；若该区没有这个组的 manifest，任务不能
    假装成功（否则文件留在别处，状态却可能被同步）。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    manifests = list(trash.glob("manifest-*.json"))
    assert manifests, "apply 后应留下 manifest"
    for manifest in manifests:
        manifest.unlink()
    before = sorted(str(path) for path in trash.rglob("*"))

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "reportPath": str(report_path), "groupIds": [1]},
    )
    assert response.status_code == 409, response.text
    assert _error_code(response) == "restore_changed"
    assert response.json()["detail"]["current"]["groupIds"] == [1]
    assert sorted(str(path) for path in trash.rglob("*")) == before
    assert not (data / "docs" / "报告 - 副本.pdf").exists()


# ---------------------------------------------------------------------------
# POST /api/restore：令牌路径，令牌结构
# ---------------------------------------------------------------------------


def test_token_restore_rejects_missing_token_fields(client, report_path: Path, tmp_path: Path):
    """令牌缺字段（空对象）：RestoreToken.from_dict 失败 → restore_changed。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    response = client.post(
        "/api/restore",
        json={"trash": str(trash), "restoreId": body["restoreId"], "restoreToken": {}},
    )
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
    assert "缺少字段" in response.json()["detail"]["message"]


def test_token_restore_rejects_wrong_kind(client, report_path: Path, tmp_path: Path):
    """令牌 kind 被改成 plan_token：契约层在摘要校验前拒绝。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    token = json.loads(json.dumps(body["restoreToken"]))
    token["kind"] = "plan_token"
    response = _post_token(client, trash, {**body, "restoreToken": token})
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
    assert "kind" in response.json()["detail"]["message"]


def test_token_restore_rejects_tampered_digest(client, report_path: Path, tmp_path: Path):
    """改 manifestSignature 但不重算 digest：摘要不匹配 → restore_changed。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    token = json.loads(json.dumps(body["restoreToken"]))
    token["manifestSignature"] = "0" * 64
    response = _post_token(client, trash, {**body, "restoreToken": token})
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
    assert "摘要" in response.json()["detail"]["message"]


def test_token_restore_rejects_expired_preview(client, report_path: Path, tmp_path: Path):
    """预览超过 TTL：get 视为不存在，返回 preview_required 且记录被清除。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    prepared = client.app.state.restores.get(body["restoreId"])
    assert prepared is not None
    prepared.expires_at = time.monotonic() - 1

    response = _post_token(client, trash, body)
    assert response.status_code == 409
    assert _error_code(response) == "preview_required"
    assert client.app.state.restores.get(body["restoreId"]) is None


# ---------------------------------------------------------------------------
# POST /api/restore：令牌路径，预览后的磁盘变化
# ---------------------------------------------------------------------------


def test_token_restore_rejects_cross_drive_report_root(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """报告扫描根跨盘、隔离区在本盘：执行必须 422 trash_invalid。

    回归用例：契约 §14 第 22 条要求执行层校验
    ``drive_of(report.root) == drive_of(trash)``；修复前令牌路径没有这条
    校验，伪造报告可以把还原变成跨卷复制+删除。
    """
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    report_drive = tmp_path.drive[:1].upper()
    cross_drive = "Z" if report_drive != "Z" else "Y"
    payload["scan"]["root"] = f"{cross_drive}:\\scanned"
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    response = _post_token(client, trash, body)
    if response.status_code == 200:
        # 当前实现会真的启动任务；先等它结束，避免后台线程跨过临时目录生命周期。
        _wait(client, response.json()["id"])
    assert response.status_code == 422
    assert _error_code(response) == "trash_invalid"


def test_token_restore_rejects_changed_report(client, report_path: Path, tmp_path: Path):
    """预览后报告内容变化：409 report_changed（报告身份优先于锁内还原复核）。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["scan"]["filesScanned"] += 1
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    response = _post_token(client, trash, body)
    assert response.status_code == 409
    assert _error_code(response) == "report_changed"


def test_token_restore_rejects_deleted_trash(
    client, report_path: Path, tmp_path: Path
):
    """预览后整个隔离区目录被删：执行前 isdir 检查失败 → 422 trash_invalid。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    shutil.rmtree(trash)

    response = _post_token(client, trash, body)
    assert response.status_code == 422
    assert _error_code(response) == "trash_invalid"
    assert "不存在" in response.json()["detail"]["message"]


def test_token_restore_rejects_changed_manifest_mtime(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """预览后只改 manifest 的 mtime（内容不变）：签名变化 → restore_changed。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    manifest = next(trash.glob("manifest-*.json"))
    os.utime(manifest, (1_700_000_000, 1_700_000_000))

    response = _post_token(client, trash, body)
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
    assert not (data / "docs" / "报告 - 副本.pdf").exists(), "复核失败不得移动任何文件"
    assert any(path.name == "报告 - 副本.pdf" for path in trash.rglob("*"))


def test_token_restore_rejects_added_manifest(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """预览后新增同报告 manifest：选中 manifest 子集多一行 → restore_changed。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    manifest = next(trash.glob("manifest-*.json"))
    (trash / "manifest-20260101-000001.json").write_text(
        manifest.read_text(encoding="utf-8"), encoding="utf-8"
    )

    response = _post_token(client, trash, body)
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
    assert not (data / "docs" / "报告 - 副本.pdf").exists()


def test_token_restore_missing_payload_is_action_level(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """预览后删除选中 payload：不触发 restore_changed，而是动作级 missing。

    契约 §6.2 第 3 条：还原只比较隔离区身份（path+marker+truncated）与本次
    manifest 签名，payload 摘要属于清空口径。删掉的单个文件在任务里记
    missingFiles，其余动作照常还原。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash, group_ids=[1])

    action = next(item for item in _manifest_actions(trash) if item["groupId"] == 1)
    victim = Path(action["dst"])
    victim.unlink()

    response = _post_token(client, trash, body)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 1
    assert task["missingFiles"] == 1
    assert not Path(action["src"]).exists(), "被删除的 payload 不能凭空还原"


# ---------------------------------------------------------------------------
# POST /api/restore：令牌路径，目标冲突与占用
# ---------------------------------------------------------------------------


def test_token_restore_skip_conflict(client, report_path: Path, data: Path, tmp_path: Path):
    """onConflict=skip：原位置已存在文件时跳过该动作，冲突文件与隔离区副本都保留。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash, group_ids=[1], on_conflict="skip")

    conflict = write_file(data / "docs" / "报告 - 副本.pdf", size=100)

    response = _post_token(client, trash, body)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 1
    assert task["skippedFiles"] == 1
    assert task["failedFiles"] == 0
    assert conflict.stat().st_size == 100, "冲突文件不能被覆盖"
    assert (data / "docs" / "报告 - 副本(2).pdf").is_file()
    assert any(path.name == "报告 - 副本.pdf" for path in trash.rglob("*")), "跳过的副本留在隔离区"


def test_token_restore_rename_conflict(client, report_path: Path, data: Path, tmp_path: Path):
    """onConflict=rename：冲突时另存为 .restored-N，原冲突文件与两份数据都保留。"""
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash, group_ids=[1], on_conflict="rename")

    conflict = write_file(data / "docs" / "报告 - 副本.pdf", size=100)

    response = _post_token(client, trash, body)
    assert response.status_code == 200, response.text
    task = _wait(client, response.json()["id"])
    assert task["state"] == "succeeded", task
    assert task["restoredFiles"] == 2
    assert task["failedFiles"] == 0
    assert conflict.stat().st_size == 100
    restored_as = data / "docs" / "报告 - 副本.restored-1.pdf"
    assert restored_as.is_file(), "rename 必须生成 .restored-N 而不是覆盖"
    assert restored_as.stat().st_size == SIZE


def test_token_restore_busy_trash_keeps_preview(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """隔离区被另一个句柄锁住：409 trash_busy；令牌回存，锁释放后可直接重试。"""
    from dupfind.trash import TrashLock

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash)

    held = TrashLock(str(trash))
    held.acquire()
    try:
        response = _post_token(client, trash, body)
    finally:
        held.release()

    assert response.status_code == 409, response.text
    assert _error_code(response) == "trash_busy"
    assert client.app.state.restores.get(body["restoreId"]) is not None, "忙不算消耗预览"
    assert not (data / "docs" / "报告 - 副本.pdf").exists()

    retry = _post_token(client, trash, body)
    assert retry.status_code == 200, retry.text
    assert _wait(client, retry.json()["id"])["state"] == "succeeded"


def test_token_restore_locked_payload_fails_task(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """隔离区 payload 被独占打开：任务进入 failed，单文件失败不崩溃、不中断整批。"""
    from dupfind.win32 import close_handle, open_exclusive

    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash, group_ids=[1])

    payload_file = next(path for path in trash.rglob("*.pdf") if path.is_file())
    handle = open_exclusive(str(payload_file))
    try:
        response = _post_token(client, trash, body)
        assert response.status_code == 200, response.text
        task = _wait(client, response.json()["id"])
    finally:
        close_handle(handle)

    assert task["state"] == "failed", task
    assert task["failedFiles"] == 1
    assert task["restoredFiles"] == 1, "同组另一个文件应正常还原"
    assert task["message"] == "部分动作失败"
    assert payload_file.is_file(), "移动失败的文件必须留在隔离区"


def test_token_restore_rejects_mismatched_request_group_ids(
    client, report_path: Path, data: Path, tmp_path: Path
):
    """请求 groupIds 与预览令牌不一致：必须 409 restore_changed。

    回归用例：契约 §6.2 第 2 条要求执行请求的 groupIds 与令牌完全一致；
    修复前 ``_start_token_restore`` 完全忽略请求体里的 groupIds，照常按
    令牌执行并返回 200。
    """
    trash = tmp_path / "trash"
    _apply_all(client, report_path, trash)
    body = _token_preview(client, report_path, trash, group_ids=[1])

    response = _post_token(client, trash, body, groupIds=[2])
    if response.status_code == 200:
        # 当前实现会真的启动任务并发还原文件；先等它结束，避免后台线程
        # 越过了临时目录的生命周期。
        _wait(client, response.json()["id"])
    assert response.status_code == 409
    assert _error_code(response) == "restore_changed"
