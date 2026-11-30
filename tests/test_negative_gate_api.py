"""门禁与只读/轻量 API 的负向用例（第 4 批收口）。

覆盖两条链路：

* ``dupfind/web/gate.py`` 的 Host / Origin / ``X-Dupfind-Client`` 门禁；
* ``/api/tasks``、``/api/reports``、``/api/scan``、``/api/report``、
  ``/api/browse``、``/api/reveal``、``/api/ignore``、``/api/report/state``
  的请求形状校验与未知任务 404。

产品错误体有两种形状：契约路径返回 ``{"detail": {"code", "message"}}``，
门禁与历史 ``HTTPException`` 路径返回 ``{"detail": "中文消息"}``。本文件
两种都断言到具体原因（错误码或消息前缀），不只断言 4xx。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from report_fixtures import write_file, write_report

from dupfind.web.disposal import DisposalTaskManager
from dupfind.web.server import create_app
from dupfind.web.tasks import ScanTaskManager

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

WEB_BASE_URL = "http://127.0.0.1:8123"
CLIENT_HEADER = "X-Dupfind-Client"


@pytest.fixture
def app(tmp_path: Path):
    """每个用例独立的 Web 应用：报告目录与忽略清单都落在 tmp_path。"""
    return create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )


@pytest.fixture
def client(app, web_client):
    """带 loopback base_url 与 ``X-Dupfind-Client: web`` 的浏览器等价客户端。"""
    return web_client(app)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """报告里引用的一组真实文件。"""
    root = tmp_path / "data"
    root.mkdir()
    write_file(root / "报告.pdf")
    write_file(root / "报告 - 副本.pdf")
    return root


@pytest.fixture
def report_path(tmp_path: Path, data: Path) -> Path:
    """合法报告：扫描根是 tmp_path，组内文件在 tmp_path/data 下。"""
    return write_report(tmp_path, [[data / "报告.pdf", data / "报告 - 副本.pdf"]])


# ---------------------------------------------------------------------------
# A. 门禁：Host / Origin / 客户端头 / 方法
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("endpoint", "host"),
    [
        ("/api/tasks", "evil.example:8123"),
        ("/api/reports", ""),
        ("/api/browse", "[fe80::1]:8123"),
    ],
    ids=[
        "任务列表-带端口的外部域名",
        "报告列表-空Host",
        "浏览-带端口的外部IPv6",
    ],
)
def test_gate_rejects_non_loopback_host(client, endpoint, host):
    """Host 解析的三个分支（域名/空串/方括号 IPv6）都必须拒绝。"""
    response = client.get(endpoint, headers={"host": host})
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert isinstance(detail, str), "门禁不占用契约错误码表，detail 是字符串"
    assert detail.startswith("拒绝非本机 Host:")
    assert (host or "(空)") in detail


@pytest.mark.parametrize(
    ("endpoint", "origin"),
    [
        ("/api/scan", "null"),
        ("/api/reveal", "http://localhost.evil.example:8123"),
        ("/api/report/state", "http://192.168.1.5:8123"),
    ],
    ids=[
        "扫描-null字面量Origin",
        "定位-localhost后缀伪装",
        "状态-本机Host配局域网Origin",
    ],
)
def test_gate_rejects_cross_site_origin_before_body_validation(client, endpoint, origin):
    """门禁先于路由校验：请求体为空时也只报 Origin，不报字段缺失。"""
    response = client.post(endpoint, json={}, headers={"origin": origin})
    assert response.status_code == 403
    assert response.json()["detail"] == f"拒绝跨站 Origin: {origin}"


def test_gate_rejects_wrong_client_header_value(client):
    """变更方法缺 ``X-Dupfind-Client: web``（这里给 curl）一律 403。"""
    response = client.post("/api/empty", json={}, headers={CLIENT_HEADER: "curl"})
    assert response.status_code == 403
    assert response.json()["detail"] == "缺少 X-Dupfind-Client: web 请求头"


def test_gate_checks_delete_method_before_routing(app, client):
    """DELETE 同样受门禁：缺客户端头时 403 优先于路由的 405。"""
    with TestClient(app, base_url=WEB_BASE_URL) as bare:
        blocked = bare.delete("/api/tasks")
    assert blocked.status_code == 403
    assert blocked.json()["detail"] == "缺少 X-Dupfind-Client: web 请求头"

    # 对照：带客户端头的同一请求通过门禁，由路由给出 405
    allowed = client.delete("/api/tasks")
    assert allowed.status_code == 405
    assert allowed.json()["detail"] == "Method Not Allowed"


def test_gate_allows_readonly_get_without_origin(client):
    """同源 GET/导航不带 Origin，只校验 Host，必须放行（正向对照）。"""
    response = client.get("/api/tasks")
    assert response.status_code == 200
    assert set(response.json()) == {"scan", "disposal"}


# ---------------------------------------------------------------------------
# B1. /api/tasks 与 /api/reports 的 limit 查询参数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "message_fragment"),
    [
        ("abc", "valid integer"),
        (-1, "greater than or equal to 1"),
    ],
    ids=["任务列表-非整数", "任务列表-小于下限"],
)
def test_tasks_limit_query_validation(client, limit, message_fragment):
    """limit 的两个拒绝分支：无法解析为整数、小于 ge=1 下限。"""
    response = client.get("/api/tasks", params={"limit": limit})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert message_fragment in detail["message"]


@pytest.mark.parametrize(
    ("limit", "message_fragment"),
    [
        ("abc", "valid integer"),
        (1000, "less than or equal to 200"),
    ],
    ids=["报告列表-非整数", "报告列表-超过上限"],
)
def test_reports_limit_query_validation(client, limit, message_fragment):
    """报告列表上限是 200：非整数与超上限分别由 Pydantic 拦下。"""
    response = client.get("/api/reports", params={"limit": limit})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert message_fragment in detail["message"]


# ---------------------------------------------------------------------------
# B2. /api/scan 请求体与根路径
# ---------------------------------------------------------------------------


def test_scan_rejects_missing_root(client):
    """请求体缺 root：Pydantic 必填字段错误 → config_invalid 422。"""
    response = client.post("/api/scan", json={})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "body.root: Field required" in detail["message"]


def test_scan_rejects_empty_root(client):
    """root 为空串：min_length=1 拒绝 → config_invalid 422。"""
    response = client.post("/api/scan", json={"root": ""})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "at least 1 character" in detail["message"]


def test_scan_rejects_missing_directory(client, tmp_path):
    """root 指向不存在的路径：_validate_root 的 isdir 分支 → 400。"""
    missing = tmp_path / "no-such-root"
    response = client.post("/api/scan", json={"root": str(missing)})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail == f"根路径必须是存在的本地盘符路径: {missing}"


def test_scan_rejects_unc_root(client):
    """UNC 路径没有本地盘符：_validate_root 的 drive 分支 → 400。"""
    unc = r"\\server\share"
    response = client.post("/api/scan", json={"root": unc})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail == f"根路径必须是存在的本地盘符路径: {unc}"


def test_scan_rejects_unparsable_min_size(client, tmp_path):
    """minSize 无法被 parse_size 解析 → 400，错误里带 min-size 前缀。"""
    response = client.post("/api/scan", json={"root": str(tmp_path), "minSize": "abc"})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("min-size 无法解析:")


def test_scan_rejects_negative_max_depth(client, tmp_path):
    """maxDepth 为负：根路径与 minSize 合法之后仍要拒绝 → 400。"""
    response = client.post("/api/scan", json={"root": str(tmp_path), "maxDepth": -1})
    assert response.status_code == 400
    assert response.json()["detail"] == "max-depth 不能为负"


# ---------------------------------------------------------------------------
# B3. /api/report 的 path 查询参数与报告内容
# ---------------------------------------------------------------------------


def test_report_requires_path_query(client):
    """/api/report 缺 path 查询参数 → config_invalid 422。"""
    response = client.get("/api/report")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "query.path: Field required" in detail["message"]


def test_report_rejects_directory_with_json_suffix(client, tmp_path):
    """后缀是 .json 的目录：stat 成功但不是文件 → report_missing 404。"""
    directory = tmp_path / "directory.json"
    directory.mkdir()
    response = client.get("/api/report", params={"path": str(directory)})
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["code"] == "report_missing"
    assert detail["message"].startswith("报告不是文件:")


def test_report_rejects_invalid_json(client, tmp_path):
    """内容是非法 JSON 的报告：load_report 失败 → 422（字符串 detail）。"""
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    response = client.get("/api/report", params={"path": str(broken)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("报告不是合法 JSON:")


# ---------------------------------------------------------------------------
# B4. /api/browse 目录选择器
# ---------------------------------------------------------------------------


def test_browse_rejects_file_path(client, tmp_path):
    """路径存在但是文件：只列子目录的浏览接口必须拒绝。"""
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"x")
    response = client.get("/api/browse", params={"path": str(plain)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert detail["message"].startswith("不是目录:")


def test_browse_rejects_unc_path(client):
    """UNC 路径会被带到局域网共享，浏览接口明确拒绝。"""
    unc = r"\\server\share"
    response = client.get("/api/browse", params={"path": unc})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert detail["message"].startswith("不接受 UNC/扩展前缀路径:")


def test_browse_rejects_dotdot_segment(client, data):
    """路径含 ``..`` 段：必须在 normpath 折叠前拒绝。"""
    escaped = f"{data}\\..\\data"
    response = client.get("/api/browse", params={"path": escaped})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert detail["message"].startswith("路径包含 '..':")


# ---------------------------------------------------------------------------
# B5. /api/reveal 的请求体与路径归属
# ---------------------------------------------------------------------------


def test_reveal_requires_path_field(client, report_path):
    """请求体缺 path：Pydantic 必填字段错误 → config_invalid 422。"""
    response = client.post("/api/reveal", json={"reportPath": str(report_path)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "body.path: Field required" in detail["message"]


def test_reveal_rejects_dotdot_segment(client, report_path, data):
    """路径含 ``..`` 段：先于「是否属于结果」的判定被拒绝。"""
    escaped = f"{data}\\..\\data\\报告.pdf"
    response = client.post(
        "/api/reveal", json={"reportPath": str(report_path), "path": escaped}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "report_invalid"
    assert detail["message"].startswith("路径含空段或 '.'/'..':")


def test_reveal_rejects_listed_path_outside_scan_root(client, tmp_path):
    """文件列在报告里、但 canonical 不在扫描根下：reveal 的第二道范围检查拒绝。"""
    scan_root = tmp_path / "scan-root"
    scan_root.mkdir()
    inside = write_file(scan_root / "inside.pdf")
    outside = write_file(tmp_path / "outside.pdf")
    report = write_report(scan_root, [[inside, outside]], name="report-outside.json")

    response = client.post(
        "/api/reveal", json={"reportPath": str(report), "path": str(outside)}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "report_invalid"
    assert detail["message"].startswith("路径不在扫描根下:")


def test_reveal_rejects_missing_report(client, tmp_path, data):
    """reportPath 指向不存在的 .json：report_missing 404，而不是去启动资源管理器。"""
    response = client.post(
        "/api/reveal",
        json={"reportPath": str(tmp_path / "absent.json"), "path": str(data / "报告.pdf")},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "report_missing"


# ---------------------------------------------------------------------------
# B6. /api/ignore 与 /api/report/state
# ---------------------------------------------------------------------------


def test_ignore_delete_requires_path_query(client):
    """DELETE /api/ignore 缺 path 查询参数 → config_invalid 422。"""
    response = client.delete("/api/ignore")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "query.path: Field required" in detail["message"]


def test_ignore_get_rejects_corrupt_ignore_file(client, tmp_path):
    """忽略清单不是合法 JSON：读取路径返回 422 与具体原因。"""
    (tmp_path / "dupfind-ignore.json").write_text("{broken", encoding="utf-8")
    response = client.get("/api/ignore")
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("忽略清单不是合法 JSON:")


def test_ignore_post_rejects_corrupt_ignore_file(client, tmp_path, data):
    """加入条目前先读旧清单：损坏时写路径返回 400，且不得覆盖原文件。"""
    broken = tmp_path / "dupfind-ignore.json"
    broken.write_text("{broken", encoding="utf-8")
    response = client.post("/api/ignore", json={"path": str(data)})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("忽略清单不是合法 JSON:")
    assert broken.read_text(encoding="utf-8") == "{broken", "损坏的清单不能被静默改写"


def test_report_state_requires_group_id(client, report_path):
    """PUT 手动状态缺 groupId：Pydantic 必填字段错误 → config_invalid 422。"""
    response = client.post("/api/report/state", json={"reportPath": str(report_path)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "config_invalid"
    assert "body.groupId: Field required" in detail["message"]


# ---------------------------------------------------------------------------
# B7. 未知任务 404
# ---------------------------------------------------------------------------


def test_scan_cancel_unknown_task_returns_404(client):
    """取消一个不存在的扫描任务 → 404，detail 是固定的「任务不存在」。"""
    response = client.post("/api/scan/not-a-task/cancel")
    assert response.status_code == 404
    assert response.json()["detail"] == "任务不存在"
