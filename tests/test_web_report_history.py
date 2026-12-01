"""报告历史：列表元数据、时效标记与删除端点的安全边界。

列表只读报告前缀（``scan`` 在顶层对象最前面），处置摘要只读
``<report>.state.json``；删除只删报告目录的直接子文件，拒绝越界路径与
符号链接 / junction 逃逸。负向用例断言**具体错误码**，不只断言 4xx。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from dupfind.report import load_report
from dupfind.report_state import record_apply_result, set_manual_group_state, state_path_for
from report_fixtures import SIZE, write_file, write_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


def _make_client(web_client, tmp_path: Path, report_dir: Path):
    from web_fixtures import make_app

    app = make_app(tmp_path, report_dir=report_dir)
    return web_client(app)


def _rows(client, **params) -> dict:
    response = client.get("/api/reports", params=params or None)
    assert response.status_code == 200, response.text
    return response.json()


def _error_code(response) -> str:
    body = response.json()
    detail = body.get("detail")
    assert isinstance(detail, dict), f"契约错误体应为对象：{body!r}"
    return detail["code"]


def _pair(tmp_path: Path, stem: str = "报告") -> list[Path]:
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    return [write_file(root / f"{stem}.pdf"), write_file(root / f"{stem} - 副本.pdf")]


# ---------------------------------------------------------------------------
# 列表字段
# ---------------------------------------------------------------------------


def test_list_exposes_history_fields(tmp_path, web_client):
    """一行历史要能回答：扫的哪、何时、多久、几组、能省多少、处置到哪。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    pair = _pair(tmp_path)
    report = write_report(tmp_path, [pair, pair], name="scan.json")
    report.rename(reports / "scan.json")

    with _make_client(web_client, tmp_path, reports) as client:
        body = _rows(client)

    assert body["readable"] is True
    assert body["total"] == 1
    row = body["reports"][0]
    assert row["name"] == "scan.json"
    assert row["root"] == str(tmp_path)
    assert row["durationMs"] == 1
    assert row["groups"] == 2
    assert row["confirmedGroups"] == 2
    assert row["savingsBytes"] == 2 * SIZE
    assert row["partial"] is False
    assert row["freshness"] == "fresh"
    assert row["canClean"] is True
    assert row["metadata"] == "ok"
    assert row["disposal"] is None, "没有状态文件时不能冒充「全部待处理」"


def test_list_summarizes_recorded_disposal_state(tmp_path, web_client):
    """处置摘要只读 state 文件：已处置 / 已忽略的组数如实呈现。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    pair = _pair(tmp_path)
    report = write_report(tmp_path, [pair, pair], name="scan.json")
    document = load_report(report)
    record_apply_result(document, {1: ("handled", 1, SIZE)})
    set_manual_group_state(document, 2, "ignored")
    report.rename(reports / "scan.json")
    state_path_for(report).rename(reports / "scan.json.state.json")

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]

    assert row["disposal"] == {"handled": 1, "partial": 0, "ignored": 1, "pending": 0}


def test_list_marks_expired_report_and_disables_clean(tmp_path, web_client):
    """超过 24 小时：标 expired，canClean 必须为 False —— 不伪造「可用」。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    write_report(
        tmp_path,
        [_pair(tmp_path)],
        name="old.json",
        started_at="2020-01-01T00:00:00+08:00",
    ).rename(reports / "old.json")

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]

    assert row["freshness"] == "expired"
    assert row["canClean"] is False


def test_list_marks_partial_scan_and_unknown_age(tmp_path, web_client):
    """partial 与时间不可确认都关闭清理入口，且各自如实标记。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    write_report(tmp_path, [_pair(tmp_path)], name="partial.json", partial=True).rename(
        reports / "partial.json"
    )
    write_report(tmp_path, [_pair(tmp_path)], name="badtime.json", started_at="不是时间").rename(
        reports / "badtime.json"
    )

    with _make_client(web_client, tmp_path, reports) as client:
        rows = {row["name"]: row for row in _rows(client)["reports"]}

    assert rows["partial.json"]["partial"] is True
    assert rows["partial.json"]["canClean"] is False
    assert rows["badtime.json"]["freshness"] == "age_unknown"
    assert rows["badtime.json"]["canClean"] is False


def test_list_handles_report_without_summary(tmp_path, web_client):
    """旧报告没有 scan.summary：组数显示未知，绝不整份解析去凑数字。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    write_report(tmp_path, [_pair(tmp_path), _pair(tmp_path, "照片")], name="legacy.json", summary=None).rename(
        reports / "legacy.json"
    )

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]

    assert row["groups"] is None
    assert row["confirmedGroups"] is None
    assert row["savingsBytes"] is None
    assert row["freshness"] == "fresh"


def test_list_does_not_parse_whole_report(tmp_path, web_client):
    """groups 内容是坏的也不影响列表：列表只读前缀，解析交给 /api/report。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    report = write_report(tmp_path, [_pair(tmp_path)], name="broken-groups.json")
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload["groups"] = "这不是数组"
    report.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    report.rename(reports / "broken-groups.json")

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]
        # 对照：整份解析会失败
        assert client.get("/api/report", params={"path": str(reports / "broken-groups.json")}).status_code == 422

    assert row["metadata"] == "ok"
    assert row["groups"] == 1


def test_list_reports_truncated_prefix_as_unknown(tmp_path, web_client):
    """scan 被埋在 256 KiB 前缀之后：metadata=truncated，时间未知且不可清理。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    padding = "x" * (300 * 1024)
    text = (
        '{"version": 1, "padding": "' + padding + '", '
        '"scan": {"root": "F:\\\\data", "startedAt": "2026-01-01T00:00:00+08:00", "partial": false}, '
        '"groups": []}'
    )
    (reports / "deep.json").write_text(text, encoding="utf-8")

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]

    assert row["metadata"] == "truncated"
    assert row["freshness"] == "age_unknown"
    assert row["canClean"] is False
    assert row["groups"] is None


# ---------------------------------------------------------------------------
# 删除：正向
# ---------------------------------------------------------------------------


def test_delete_report_removes_file_state_and_keeps_trash(tmp_path, web_client):
    """删报告连同自己的 .state.json；隔离区里的文件一个都不许动。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    pair = _pair(tmp_path)
    report = write_report(tmp_path, [pair, pair], name="scan.json")
    document = load_report(report)
    record_apply_result(document, {1: ("handled", 1, SIZE)})
    report.rename(reports / "scan.json")
    state_path_for(report).rename(reports / "scan.json.state.json")

    trash = tmp_path / "trash"
    trash.mkdir()
    kept = write_file(trash / "kept.bin")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(reports / "scan.json")})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["deleted"] is True
        assert body["stateRemoved"] is True
        # 删除后列表刷新：文件与状态记录都消失
        listing = _rows(client)
        assert listing["reports"] == []
        assert listing["total"] == 0

    assert not (reports / "scan.json").exists()
    assert not (reports / "scan.json.state.json").exists()
    assert kept.is_file(), "删除报告绝不能碰隔离区"


def test_delete_readonly_report(tmp_path, web_client):
    """只读属性的报告也要能删：与隔离区清空一样先清只读位。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    report = write_report(tmp_path, [_pair(tmp_path)], name="ro.json")
    report.rename(reports / "ro.json")
    os.chmod(reports / "ro.json", stat.S_IREAD)

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(reports / "ro.json")})

    assert response.status_code == 200, response.text
    assert not (reports / "ro.json").exists()


def test_delete_invalid_json_report(tmp_path, web_client):
    """坏报告才更需要能删：前缀非法不影响删除。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "junk.json").write_text("{不是 JSON", encoding="utf-8")

    with _make_client(web_client, tmp_path, reports) as client:
        row = _rows(client)["reports"][0]
        assert row["metadata"] == "invalid"
        response = client.delete("/api/reports", params={"path": str(reports / "junk.json")})

    assert response.status_code == 200, response.text
    assert not (reports / "junk.json").exists()


# ---------------------------------------------------------------------------
# 删除：负向（越界 / 符号链接 / 跨盘 / 只认报告文件）
# ---------------------------------------------------------------------------


def test_delete_rejects_path_outside_report_dir(tmp_path, web_client):
    """目录外的 .json 文件：report_invalid（422），文件必须还在。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = write_file(tmp_path / "outside.json")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(outside)})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert outside.is_file()


def test_delete_rejects_dotdot_escape(tmp_path, web_client):
    """``reportDir\\..\\x.json`` 规约后落在目录外，必须拒绝。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = write_file(tmp_path / "escape.json")
    sneaky = str(reports) + os.sep + ".." + os.sep + "escape.json"

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": sneaky})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert outside.is_file()


def test_delete_rejects_cross_drive_path(tmp_path, web_client):
    """别的盘上的 .json 文件即使存在也拒绝：错误码仍是 report_invalid。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    other_drive = _other_writable_drive(tmp_path)
    if other_drive is None:
        pytest.skip("没有第二个可写盘符，无法验证跨盘拒绝")
    victim = Path(tempfile.mkdtemp(prefix="dupfind-cross-", dir=str(other_drive))) / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    try:
        with _make_client(web_client, tmp_path, reports) as client:
            response = client.delete("/api/reports", params={"path": str(victim)})
        assert response.status_code == 422
        assert _error_code(response) == "report_invalid"
        assert victim.is_file(), "跨盘路径不得被删除"
    finally:
        victim.unlink(missing_ok=True)
        victim.parent.rmdir()


def test_delete_rejects_state_file(tmp_path, web_client):
    """``.state.json`` 是内部文件，不能通过删除端点清掉。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    write_report(tmp_path, [_pair(tmp_path)], name="scan.json").rename(reports / "scan.json")
    state_file = reports / "scan.json.state.json"
    state_file.write_text("{}", encoding="utf-8")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(state_file)})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert state_file.is_file()


def test_delete_rejects_non_json_file(tmp_path, web_client):
    reports = tmp_path / "reports"
    reports.mkdir()
    notes = reports / "notes.txt"
    notes.write_text("x", encoding="utf-8")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(notes)})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert notes.is_file()


def test_delete_missing_report_returns_404(tmp_path, web_client):
    reports = tmp_path / "reports"
    reports.mkdir()

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(reports / "gone.json")})

    assert response.status_code == 404
    assert _error_code(response) == "report_missing"


def test_delete_rejects_junction_escape(tmp_path, web_client):
    """``reportDir\\link\\x.json`` 经 junction 指向目录外：拒绝且不动真实文件。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = write_file(outside / "victim.json")
    link = reports / "link"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(link / "victim.json")})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert victim.is_file(), "顺着 junction 删到了报告目录之外"


def test_delete_rejects_reparse_report_entry(tmp_path, web_client):
    """报告路径本身是重解析点（junction 伪装成 .json）：直接拒绝。

    不需要管理员权限，因此这条在普通账号下也能跑，覆盖 ``_is_reparse``
    分支；真正的文件符号链接见下一条用例（可能需要开发者模式）。
    """
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = write_file(outside / "victim.json")
    link = reports / "linked.json"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"无法创建 junction：{result.stderr.strip()}")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(link)})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert victim.is_file()
    assert link.is_dir(), "junction 本身不能被删除"


def test_delete_rejects_symlink_file(tmp_path, web_client):
    """报告本身是符号链接：拒绝，绝不删链接指向的真实文件。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = write_file(outside / "victim.json")
    link = reports / "linked.json"
    try:
        os.symlink(victim, link)
    except OSError:
        # 未开启开发者模式时回退到 mklink（需要管理员权限）
        result = subprocess.run(
            ["cmd", "/c", "mklink", str(link), str(victim)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip(f"无法创建符号链接：{result.stderr.strip()}")

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports", params={"path": str(link)})

    assert response.status_code == 422
    assert _error_code(response) == "report_invalid"
    assert victim.is_file(), "删链接变成了删链接指向的真实文件"


def test_delete_requires_query_path(tmp_path, web_client):
    """缺 path 参数由请求校验拦下（config_invalid），不是悄悄删掉什么。"""
    reports = tmp_path / "reports"
    reports.mkdir()

    with _make_client(web_client, tmp_path, reports) as client:
        response = client.delete("/api/reports")
        empty = client.delete("/api/reports", params={"path": ""})

    assert response.status_code == 422
    assert _error_code(response) == "config_invalid"
    assert empty.status_code == 422
    assert _error_code(empty) == "config_invalid"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _other_writable_drive(tmp_path: Path) -> Path | None:
    """找一个与 ``tmp_path`` 不同且可写的盘符根；没有则返回 None。"""
    current = tmp_path.drive.upper()
    for letter in ("C:", "D:", "E:", "F:", "G:"):
        if letter == current:
            continue
        root = Path(letter + os.sep)
        if not root.exists():
            continue
        try:
            probe = tempfile.mkdtemp(prefix="dupfind-probe-", dir=str(root))
        except OSError:
            continue
        Path(probe).rmdir()
        return root
    return None
