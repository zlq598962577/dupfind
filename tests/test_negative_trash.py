"""隔离区与清空的负向场景：假隔离区、假 manifest、指纹复核与清空前置校验。

覆盖三个 Web 入口与一个契约层入口：

* ``GET /api/trash`` —— 隔离区中心必须把不可信的 marker 标成
  ``reason=trash_invalid``，且只读（payload 一个字节都不动）；
* ``GET /api/empty/preview`` —— 清空预览必须拒绝假目录、假 manifest 与损坏的
  marker；截断/缺少 marker 要用可机器判断的字段（``truncated`` /
  ``fingerprintError``）表达，不能静默当作完整结果；
* ``POST /api/empty`` —— 不可逆操作的前置校验：确认、路径、指纹结构与锁内
  重算；任何拒绝都必须伴随磁盘零变化；
* ``restore.validate_action`` —— 伪造 manifest 的 ``dst`` 越界（``..``、跨盘、
  绝对路径逃逸）必须在执行前被拒绝。

隔离区布局遵循 ``<trash>/<盘符>/<原路径>``，盘符一律取自 ``tmp_path.drive``，
不写死字母。marker 只用 ``TrashManager.ensure()`` 给新建目录写入 —— 这与
产品「绝不祝福已有目录」的语义一致。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

SIZE = 4096


@pytest.fixture
def client(tmp_path: Path, web_client):
    """独立的 Web 应用：报告目录、配置、缓存与忽略清单都落在 tmp_path。"""
    from web_fixtures import make_app

    return web_client(make_app(tmp_path))


# ---------------------------------------------------------------------------
# 构造工具
# ---------------------------------------------------------------------------


def _make_trash(tmp_path: Path, name: str = "trash") -> Path:
    """建一个 dupfind 自己新建的真隔离区（会写 ``.dupfind-trash.json``）。

    ``TrashManager.ensure()`` 只给不存在的目录写 marker；给已有资料目录补
    marker 会把它「祝福」成可被清空的目标，产品刻意不允许。
    """
    from dupfind.trash import TrashManager

    trash = tmp_path / name
    TrashManager(str(trash)).ensure()
    return trash


def _add_payload(trash: Path, name: str = "a.bin") -> Path:
    """按 ``<trash>/<盘符>/<相对路径>`` 布局放一个 payload 文件。"""
    letter = trash.drive[:1].upper()
    path = trash / letter / "data" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * SIZE)
    return path


def _write_manifest(
    trash: Path,
    actions: list[dict],
    *,
    name: str = "manifest-20260101-000000.json",
    version: int = 1,
    trash_field: str | None = None,
) -> Path:
    """按 apply 产出的形状写一份 manifest 快照（actions 原样落盘，便于造坏数据）。"""
    trash.mkdir(parents=True, exist_ok=True)
    path = trash / name
    payload = {
        "version": version,
        "createdAt": "2026-01-01T00:00:00+08:00",
        "report": None,
        "trash": str(trash) if trash_field is None else trash_field,
        "actions": actions,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _action(source: str | Path, target: str | Path, *, group_id: int = 1) -> dict:
    return {
        "groupId": group_id,
        "src": str(source),
        "dst": str(target),
        "size": SIZE,
        "status": "completed",
        "error": None,
    }


def _empty_preview(client, trash: Path) -> dict:
    response = client.get("/api/empty/preview", params={"trash": str(trash)})
    assert response.status_code == 200, response.text
    return response.json()


def _tree(root: Path) -> list[str]:
    return sorted(str(path) for path in root.rglob("*"))


# ---------------------------------------------------------------------------
# GET /api/trash：marker 不可信时只读报告 trash_invalid
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "expected_message"),
    [
        pytest.param("invalid-json", "标记无法读取", id="标记非法JSON"),
        pytest.param("unsupported-version", "版本不支持", id="标记版本不支持"),
        pytest.param("foreign-trash", "指向另一个目录", id="标记指向别的目录"),
    ],
)
def test_trash_center_rejects_corrupt_marker(client, tmp_path, case, expected_message):
    """marker 存在但不可信时，隔离区中心只能报告 ``trash_invalid``。

    marker 是 empty 认领目录的权威依据：读不出来 / 版本不对 / 指向别处都
    必须拒绝处理，不能回退成「没有 marker」再按文件名猜。查询是只读的，
    payload 必须原样保留。
    """
    trash = tmp_path / "trash"
    trash.mkdir()
    payload = _add_payload(trash)
    if case == "invalid-json":
        marker_text = "{not json"
    elif case == "unsupported-version":
        marker_text = json.dumps({"version": 99, "trash": str(trash)})
    else:
        marker_text = json.dumps({"version": 1, "trash": str(tmp_path / "elsewhere")})
    (trash / ".dupfind-trash.json").write_text(marker_text, encoding="utf-8")

    response = client.get("/api/trash", params={"trash": str(trash)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reason"] == "trash_invalid"
    assert body["exists"] is True
    assert body["fileCount"] == 0
    assert body["fingerprint"] is None
    assert expected_message in body["message"]
    assert payload.is_file(), "只读查询不应删除或改动 payload"


# ---------------------------------------------------------------------------
# GET /api/empty/preview：假目录 / 假 manifest / 无 marker
# ---------------------------------------------------------------------------


def test_empty_preview_requires_trash_parameter(client):
    """缺 ``trash`` 查询参数是请求形状错误 → config_invalid，不是目录非法。"""
    response = client.get("/api/empty/preview")
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "config_invalid"


def test_empty_preview_rejects_file_as_trash(client, tmp_path):
    """隔离区参数指向文件时按「不存在」的语义拒绝，文件内容不得被动。"""
    victim = tmp_path / "not-a-trash.bin"
    victim.write_bytes(b"x")

    response = client.get("/api/empty/preview", params={"trash": str(victim)})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "隔离区不存在" in detail["message"]
    assert victim.read_bytes() == b"x"


def test_empty_preview_rejects_plain_user_directory(client, tmp_path):
    """没有 marker、没有 manifest 的普通目录里混着用户资料，必须拒绝认领。"""
    innocent = tmp_path / "照片"
    innocent.mkdir()
    photo = innocent / "旅行.jpg"
    photo.write_bytes(b"JPEGDATA")

    response = client.get("/api/empty/preview", params={"trash": str(innocent)})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "看起来不是隔离区" in detail["message"]
    assert photo.is_file(), "被拒绝的普通目录里的用户资料不得被改动"


def test_empty_preview_rejects_corrupt_manifest(client, tmp_path):
    """根下有 ``manifest-<时间戳>.json`` 但内容损坏 ≠ 隔离区。

    旧实现只认文件名，会把整份资料目录当 payload；这里必须拒绝且文件保留。
    """
    innocent = tmp_path / "资料"
    innocent.mkdir()
    keep = innocent / "旅行.jpg"
    keep.write_bytes(b"JPEG")
    (innocent / "manifest-20260101-000000.json").write_text("{not json", encoding="utf-8")

    response = client.get("/api/empty/preview", params={"trash": str(innocent)})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "没有一份是有效的 dupfind 隔离区记录" in detail["message"]
    assert keep.is_file()


def test_empty_preview_rejects_manifest_for_other_trash(client, tmp_path):
    """manifest 的 trash 字段指向别的目录时，不能拿它证明本目录是隔离区。"""
    innocent = tmp_path / "资料"
    innocent.mkdir()
    keep = innocent / "旅行.jpg"
    keep.write_bytes(b"JPEG")
    _write_manifest(innocent, [], trash_field=str(tmp_path / "别的隔离区"))

    response = client.get("/api/empty/preview", params={"trash": str(innocent)})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "没有一份是有效的 dupfind 隔离区记录" in detail["message"]
    assert keep.is_file()


def test_empty_preview_rejects_unsupported_manifest_version(client, tmp_path):
    """manifest 版本不支持时不能当旧版记录猜着用。"""
    old = tmp_path / "旧版隔离区"
    old.mkdir()
    payload = _add_payload(old)
    _write_manifest(old, [], version=99)

    response = client.get("/api/empty/preview", params={"trash": str(old)})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "没有一份是有效的 dupfind 隔离区记录" in detail["message"]
    assert payload.is_file()


def test_empty_preview_ignores_malformed_action_rows(client, tmp_path):
    """actions 缺字段/类型错误的行必须被忽略，不能变成「已登记」的凭据。

    ``_parse_action`` 对非字符串 src/dst 直接丢弃；这些假动作如果被当成登记
    记录，清空预览就会少报「未登记文件」，用户也就看不到它们会被一起删除。
    """
    trash = _make_trash(tmp_path)
    payload = _add_payload(trash)
    _write_manifest(
        trash,
        [
            {"groupId": 1, "src": 123, "dst": str(payload)},
            {"groupId": 2, "src": str(payload), "dst": []},
            {"groupId": 3},
        ],
    )

    body = _empty_preview(client, trash)
    assert body["fileCount"] == 1
    assert body["manifestCount"] == 1
    assert body["unregisteredFiles"] == 1, "假动作不能被当成已登记"
    assert body["fingerprint"]["truncated"] is False

    center = client.get("/api/trash", params={"trash": str(trash)})
    assert center.status_code == 200, center.text
    assert center.json()["batches"][0]["actions"] == 0, "非法 action 行必须被忽略"
    assert payload.is_file()


def test_empty_preview_requires_adopt_for_markerless_legacy_trash(client, tmp_path):
    """旧隔离区（无 marker、manifest 的 trash 指向自己）能读，但拿不到指纹。

    指纹是清空的授权凭据；没有 marker 时必须明确提示 ``--adopt``，而不是用
    目录里的文件名猜一个指纹出来。
    """
    trash = tmp_path / "legacy-trash"
    payload = _add_payload(trash)
    letter = trash.drive[:1].upper()
    _write_manifest(trash, [_action(f"{letter}:\\data\\{payload.name}", payload)])

    body = _empty_preview(client, trash)
    assert body["fileCount"] == 1
    assert body["truncated"] is False
    assert body["fingerprint"] is None
    assert "--adopt" in body["fingerprintError"]
    assert payload.is_file()

    # 契约层直连同一路径：inspect_trash 能读，但 trash_fingerprint 必须拒绝
    from dupfind.restore import RestoreError, inspect_trash, trash_fingerprint

    with pytest.raises(RestoreError) as caught:
        trash_fingerprint(inspect_trash(trash))
    assert "--adopt" in str(caught.value)


def test_empty_preview_rejects_non_boolean_keep_manifests(client, tmp_path):
    """``keepManifests`` 只能是布尔值；非法枚举按 config_invalid 拒绝。"""
    response = client.get(
        "/api/empty/preview",
        params={"trash": str(tmp_path / "trash"), "keepManifests": "maybe"},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "keepManifests" in detail["message"]


def test_empty_preview_marks_truncated_read_only(client, tmp_path, monkeypatch):
    """枚举被上限截断时，预览仍可只读查看，但必须标记 truncated。

    指纹里的 ``truncated=true`` 与 ``fingerprintError=truncated`` 是前端禁用
    清空按钮的依据；未枚举到的文件同样会被 empty 删除。
    """
    import dupfind.restore as restore_module

    trash = _make_trash(tmp_path)
    first = _add_payload(trash, "a.bin")
    second = _add_payload(trash, "b.bin")
    monkeypatch.setattr(restore_module, "MAX_INSPECT_FILES", 1)

    body = _empty_preview(client, trash)
    assert body["truncated"] is True
    assert body["fileCount"] == 1, "截断时只展示已枚举到的部分"
    assert body["fingerprint"]["truncated"] is True
    assert body["fingerprintError"] == "truncated"
    assert first.is_file() and second.is_file(), "预览必须只读"

    # 契约层同源：截断标记必须原样进入指纹，供执行端拒绝
    from dupfind.restore import inspect_trash, trash_fingerprint

    inspection = inspect_trash(trash)
    assert inspection.truncated is True
    assert trash_fingerprint(inspection).truncated is True


def test_empty_preview_counts_unregistered_payload(client, tmp_path):
    """只有 payload、没有 manifest（但有 marker）时，所有文件都算未登记。"""
    trash = _make_trash(tmp_path)
    _add_payload(trash, "a.bin")
    _add_payload(trash, "b.bin")

    body = _empty_preview(client, trash)
    assert body["fileCount"] == 2
    assert body["manifestCount"] == 0
    assert body["unregisteredFiles"] == 2
    assert body["unregisteredBytes"] == 2 * SIZE
    assert body["fingerprint"]["truncated"] is False
    assert body["fingerprintError"] is None


def test_empty_preview_manifest_without_payload(client, tmp_path):
    """只有 manifest、没有 payload 时，预览报 0 文件但保留 1 个逻辑批次。"""
    trash = _make_trash(tmp_path)
    letter = trash.drive[:1].upper()
    ghost = trash / letter / "data" / "ghost.bin"
    _write_manifest(trash, [_action(f"{letter}:\\data\\ghost.bin", ghost)])

    body = _empty_preview(client, trash)
    assert body["fileCount"] == 0
    assert body["manifestCount"] == 1
    assert body["unregisteredFiles"] == 0
    assert body["truncated"] is False
    assert body["fingerprint"]["truncated"] is False
    assert body["fingerprintError"] is None


# ---------------------------------------------------------------------------
# POST /api/empty：请求形状与路径校验
# ---------------------------------------------------------------------------


def test_empty_requires_trash_field(client):
    """请求体缺 ``trash`` 字段 → config_invalid（请求形状错误）。"""
    response = client.post("/api/empty", json={"confirm": True})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "config_invalid"


@pytest.mark.parametrize(
    "trash",
    [
        pytest.param("relative\\trash", id="相对路径"),
        pytest.param("\\\\server\\share\\trash", id="UNC共享路径"),
    ],
)
def test_empty_rejects_nonlocal_trash_as_config_invalid(client, trash):
    """清空目标必须是本地绝对盘符路径；这类参数错误是 config_invalid。

    与 ``trash_invalid`` 的区别：后者表示「路径合法但不是隔离区」，前者表示
    「这个字符串本身就不能当路径」。
    """
    response = client.post("/api/empty", json={"trash": trash, "confirm": True})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "本地绝对路径" in detail["message"]

    # 契约层直连：validate_trash_path 不替用户把相对/UNC 路径「顺手解析」
    from dupfind.restore import RestoreError
    from dupfind.web.disposal import validate_trash_path

    with pytest.raises(RestoreError, match="本地绝对路径"):
        validate_trash_path(trash)


def test_empty_rejects_missing_directory(client, tmp_path):
    """绝对路径但目录不存在 → trash_invalid（不是 config_invalid）。"""
    response = client.post(
        "/api/empty", json={"trash": str(tmp_path / "nope"), "confirm": True}
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "隔离区不存在" in detail["message"]


def test_empty_requires_explicit_confirm(client, tmp_path):
    """``confirm=false`` 必须 409 preview_required，且磁盘零变化。

    省略 confirm 时同样按 false 处理（既有用例已覆盖省略写法，这里验证
    显式 false 不被当成「已确认」）。
    """
    trash = _make_trash(tmp_path)
    payload = _add_payload(trash)
    before = _tree(trash)

    response = client.post("/api/empty", json={"trash": str(trash), "confirm": False})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "preview_required"
    assert _tree(trash) == before
    assert payload.is_file()
    assert (trash / ".dupfind-trash.json").is_file()


# ---------------------------------------------------------------------------
# POST /api/empty：指纹结构、来源与锁内复核
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("missing-fields", id="缺必填字段"),
        pytest.param("bad-kind", id="kind非法"),
        pytest.param("numeric-mtime", id="mtimeNs是JSON数字"),
    ],
)
def test_empty_rejects_invalid_fingerprint_shape(client, tmp_path, shape):
    """指纹结构非法是请求参数错误 → config_invalid，不是「隔离区变了」。

    三种形状分别命中 ``TrashFingerprint.from_dict`` 的不同校验分支：
    缺必填字段、kind 不匹配、纳秒时间戳被写成 JSON 数字（会丢精度）。
    """
    trash = _make_trash(tmp_path)
    base = _empty_preview(client, trash)["fingerprint"]
    if shape == "missing-fields":
        fingerprint = {"kind": "trash_fingerprint"}
    elif shape == "bad-kind":
        fingerprint = {**base, "kind": "report_fingerprint"}
    else:
        fingerprint = {**base, "latestManifestMtimeNs": 123}

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": fingerprint},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "清空指纹无效" in detail["message"]


def test_empty_rejects_fingerprint_from_another_trash(client, tmp_path):
    """拿 A 隔离区的指纹去清空 B：路径不同 → trash_changed，B 磁盘零变化。"""
    first = _make_trash(tmp_path, "trash-a")
    second = _make_trash(tmp_path, "trash-b")
    fingerprint = _empty_preview(client, first)["fingerprint"]
    before = _tree(second)

    response = client.post(
        "/api/empty",
        json={"trash": str(second), "confirm": True, "fingerprint": fingerprint},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_changed"
    assert _tree(second) == before, "指纹属于别的隔离区时必须零变化"


def test_empty_rejects_fingerprint_after_payload_deleted(client, tmp_path):
    """预览之后有文件被还原/删除：指纹变化 → trash_changed，剩余文件不动。"""
    trash = _make_trash(tmp_path)
    keep = _add_payload(trash, "keep.bin")
    removed = _add_payload(trash, "removed.bin")
    fingerprint = _empty_preview(client, trash)["fingerprint"]
    removed.unlink()
    before = _tree(trash)

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": fingerprint},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_changed"
    assert _tree(trash) == before
    assert keep.is_file()


def test_empty_rejects_fingerprint_after_mtime_change(client, tmp_path):
    """预览之后 payload 的 mtime 变了：payload 摘要变化 → trash_changed。

    只比大小/数量挡不住「内容被替换成同样大小」的情况，指纹把 mtimeNs 计入
    摘要；这条用例锁住该行为。
    """
    trash = _make_trash(tmp_path)
    payload = _add_payload(trash)
    fingerprint = _empty_preview(client, trash)["fingerprint"]
    info = payload.stat()
    os.utime(payload, ns=(info.st_mtime_ns - 5_000_000_000, info.st_mtime_ns - 5_000_000_000))
    before = _tree(trash)

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": fingerprint},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_changed"
    assert _tree(trash) == before
    assert payload.is_file()


def test_empty_rejects_truncated_fingerprint(client, tmp_path, monkeypatch):
    """截断指纹即使结构完整也必须拒绝清空：未枚举到的文件同样会被删。"""
    import dupfind.restore as restore_module

    trash = _make_trash(tmp_path)
    _add_payload(trash, "a.bin")
    _add_payload(trash, "b.bin")
    monkeypatch.setattr(restore_module, "MAX_INSPECT_FILES", 1)
    fingerprint = _empty_preview(client, trash)["fingerprint"]
    assert fingerprint["truncated"] is True
    before = _tree(trash)

    response = client.post(
        "/api/empty",
        json={"trash": str(trash), "confirm": True, "fingerprint": fingerprint},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "trash_invalid"
    assert "截断" in detail["message"]
    assert _tree(trash) == before


def test_empty_rejects_keep_flag_contradiction(client, tmp_path):
    """按「一并删除 manifest」预览出的指纹，不能执行「保留 manifest」的清空。

    ``keepManifests`` 进指纹标志：两端口径不一致时锁内 same_as 必须失败，
    manifest 与 payload 都原样保留。
    """
    trash = _make_trash(tmp_path)
    payload = _add_payload(trash)
    manifest = _write_manifest(trash, [])
    response = client.get(
        "/api/empty/preview", params={"trash": str(trash), "keepManifests": False}
    )
    assert response.status_code == 200, response.text
    fingerprint = response.json()["fingerprint"]
    assert fingerprint["keepManifests"] is False
    before = _tree(trash)

    response = client.post(
        "/api/empty",
        json={
            "trash": str(trash),
            "confirm": True,
            "purgeManifests": False,
            "fingerprint": fingerprint,
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_changed"
    assert _tree(trash) == before
    assert manifest.is_file() and payload.is_file()


def test_empty_rejects_busy_trash(client, tmp_path):
    """隔离区被其它任务（CLI/第二个实例）持锁时 → trash_busy，零删除。"""
    from dupfind.web.disposal import TrashLock

    trash = _make_trash(tmp_path)
    payload = _add_payload(trash)
    lock = TrashLock(str(trash))
    lock.acquire()
    try:
        response = client.post("/api/empty", json={"trash": str(trash), "confirm": True})
    finally:
        lock.release()

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "trash_busy"
    assert payload.is_file(), "锁被占用时不得删除任何文件"


# ---------------------------------------------------------------------------
# 契约层：伪造 manifest 的 dst 越界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "expected_message"),
    [
        pytest.param("dotdot-escape", "路径包含 '..' 逃逸", id="dst含点点逃逸"),
        pytest.param("cross-drive", "dst 不在该 manifest 的 trash 目录内", id="dst跨盘绝对路径"),
        pytest.param("absolute-escape", "dst 不在该 manifest 的 trash 目录内", id="dst绝对路径逃逸"),
    ],
)
def test_validate_action_rejects_unsafe_dst(tmp_path, case, expected_message):
    """伪造 manifest 的 dst 越界必须在执行前被 ``validate_action`` 拒绝。

    三种输入命中不同分支：``..`` 段被 ``validate_source_path`` 直接拒绝；跨盘
    与同盘越界分别走 ``_is_inside`` 的 ``commonpath`` 异常与不相等分支。
    """
    from dupfind.restore import Action, validate_action

    trash = tmp_path / "trash"
    trash.mkdir()
    drive = tmp_path.drive[:1].upper()
    src = f"{drive}:\\data\\a.bin"
    if case == "dotdot-escape":
        dst = f"{drive}:\\trash\\..\\victim.bin"
    elif case == "cross-drive":
        other = "Z" if drive != "Z" else "Y"
        dst = f"{other}:\\elsewhere\\victim.bin"
    else:
        dst = str(tmp_path / "outside" / "victim.bin")

    action = Action(group_id=1, src=src, dst=dst, size=SIZE, status="completed")
    problem = validate_action(action, str(trash))
    assert problem is not None, "越界 dst 未被拒绝"
    assert expected_message in problem


# ---------------------------------------------------------------------------
# CLI --adopt：旧隔离区认领
# ---------------------------------------------------------------------------


def _legacy_trash(tmp_path: Path) -> Path:
    """旧版隔离区：有自指 manifest 和 payload，但没有 marker。"""
    trash = tmp_path / "legacy-trash"
    letter = trash.drive[:1].upper()
    payload = trash / letter / "data" / "a.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"x" * SIZE)
    (trash / "manifest-20260101-000000.json").write_text(
        json.dumps(
            {"version": 1, "trash": str(trash), "report": "report.json", "actions": []},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return trash


def test_cli_adopt_legacy_trash(tmp_path, cli):
    from dupfind.trash import TRASH_MARKER_NAME

    trash = _legacy_trash(tmp_path)
    payload = next(path for path in trash.rglob("*") if path.is_file() and path.suffix == ".bin")

    result = cli.run("empty", str(trash), "--adopt")
    assert result.returncode == 0, result.debug()
    assert (trash / TRASH_MARKER_NAME).is_file()
    assert payload.is_file(), "认领不能删除 payload"

    again = cli.run("empty", str(trash), "--adopt")
    assert again.returncode == 0, again.debug()


def test_cli_adopt_rejects_non_trash(tmp_path, cli):
    from dupfind.trash import TRASH_MARKER_NAME

    folder = tmp_path / "not-a-trash"
    folder.mkdir()
    (folder / "important.txt").write_text("keep", encoding="utf-8")

    result = cli.run("empty", str(folder), "--adopt")
    assert result.returncode == 2, result.debug()
    assert not (folder / TRASH_MARKER_NAME).exists()


def test_cli_adopt_rejects_no_dry_run(tmp_path, cli):
    trash = _legacy_trash(tmp_path)

    result = cli.run("empty", str(trash), "--adopt", "--no-dry-run")
    assert result.returncode == 2, result.debug()
    assert not (trash / ".dupfind-trash.json").exists()
