"""门禁与预置计划存储。"""

from __future__ import annotations

import sys

import pytest

from dupfind.contracts import PLAN_TOKEN_TTL_SECONDS
from dupfind.web.gate import (
    CLIENT_HEADER,
    CLIENT_VALUE,
    GATE_MAX_PLANS,
    GateRejected,
    PreparedPlan,
    PreparedPlanStore,
    check_client_header,
    check_host,
    check_origin,
    check_request,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

HOST = "127.0.0.1:8123"
WEB_HEADERS = {"host": HOST, CLIENT_HEADER: CLIENT_VALUE}


@pytest.mark.parametrize("host", ["127.0.0.1:8123", "localhost:8123", "[::1]:8123", "LOCALHOST"])
def test_host_allows_loopback(host):
    check_host(host)


@pytest.mark.parametrize(
    "host",
    ["evil.example:8123", "127.0.0.1.evil.example:8123", "", "192.168.1.5:8123"],
)
def test_host_rejects_non_loopback(host):
    with pytest.raises(GateRejected):
        check_host(host)


def test_dns_rebinding_host_is_rejected_even_with_loopback_ip():
    # 解析到 127.0.0.1 不等于 Host 是 loopback：这正是 rebinding 的形态。
    with pytest.raises(GateRejected):
        check_request("GET", {"host": "attacker.test:8123"})


@pytest.mark.parametrize("origin", [None, "", "http://127.0.0.1:8123", "http://localhost:8123"])
def test_origin_allows_same_site_and_absent(origin):
    check_origin(origin)


@pytest.mark.parametrize("origin", ["http://evil.example", "https://127.0.0.1.evil.example"])
def test_origin_rejects_cross_site(origin):
    with pytest.raises(GateRejected):
        check_origin(origin)


def test_mutation_requires_client_header():
    with pytest.raises(GateRejected):
        check_request("POST", {"host": HOST})
    with pytest.raises(GateRejected):
        check_client_header({CLIENT_HEADER: "cli"})
    check_request("POST", WEB_HEADERS)


def test_get_only_checks_host():
    check_request("GET", {"host": HOST})


def test_mutation_with_cross_site_origin_is_rejected():
    headers = dict(WEB_HEADERS)
    headers["origin"] = "http://evil.example"
    with pytest.raises(GateRejected):
        check_request("POST", headers)


def test_gate_endpoints_reject_foreign_host_and_origin(tmp_path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    with make_web_client(app) as client:
        assert client.get("/api/meta").status_code == 200
        blocked = client.get("/api/meta", headers={"host": "attacker.test"})
        assert blocked.status_code == 403
        blocked_origin = client.post(
            "/api/ignore",
            json={"path": str(tmp_path)},
            headers={"origin": "http://evil.example"},
        )
        assert blocked_origin.status_code == 403
        no_header = client.post("/api/ignore", json={"path": str(tmp_path)}, headers={CLIENT_HEADER: ""})
        assert no_header.status_code == 403


def _plan(**overrides) -> PreparedPlan:
    base = dict(
        token=None,
        report_path=r"D:\data\report.json",
        trash_dir=r"D:\_dupfind_trash",
        keep_mode="shortest",
        min_savings=0,
        verify_content=True,
        group_ids=(1,),
    )
    base.update(overrides)
    return PreparedPlan(**base)


def test_prepared_plan_store_expires_after_ttl():
    clock = {"now": 100.0}
    store = PreparedPlanStore(ttl_seconds=10, clock=lambda: clock["now"])
    plan = store.put(_plan())
    assert store.get(plan.plan_id) is plan
    clock["now"] += 9.9
    assert store.get(plan.plan_id) is plan
    clock["now"] += 0.1
    assert store.get(plan.plan_id) is None


def test_prepared_plan_store_evicts_oldest_when_full():
    clock = {"now": 0.0}
    store = PreparedPlanStore(ttl_seconds=600, max_entries=2, clock=lambda: clock["now"])
    first = store.put(_plan())
    clock["now"] = 1.0
    second = store.put(_plan())
    clock["now"] = 2.0
    third = store.put(_plan())
    assert store.get(first.plan_id) is None
    assert store.get(second.plan_id) is second
    assert store.get(third.plan_id) is third
    assert len(store) == 2


def test_prepared_plan_store_defaults_match_contract():
    store = PreparedPlanStore()
    plan = store.put(_plan())
    # put() 用同一个 now 计算两个时间戳，但浮点舍入使 (now + ttl) - now
    # 不保证精确等于 ttl（实测约 12% 的 now 会差 1 ulp），必须带容差比较。
    assert plan.expires_at - plan.created_at == pytest.approx(PLAN_TOKEN_TTL_SECONDS)
    assert GATE_MAX_PLANS >= 1


def test_prepared_plan_claim_is_single_use():
    """同一份计划只能被占用一次；占用后 get 也拿不到。"""
    store = PreparedPlanStore(ttl_seconds=600, clock=lambda: 0.0)
    plan = store.put(_plan())
    assert store.claim(plan.plan_id) is plan
    assert store.claim(plan.plan_id) is None
    assert store.get(plan.plan_id) is None


def test_prepared_plan_claim_rejects_expired():
    clock = {"now": 0.0}
    store = PreparedPlanStore(ttl_seconds=10, clock=lambda: clock["now"])
    plan = store.put(_plan())
    clock["now"] = 10.0
    assert store.claim(plan.plan_id) is None


@pytest.mark.parametrize(
    ("bind_host", "expected"),
    [
        ("127.0.0.1", {"127.0.0.1", "localhost", "::1", "[::1]"}),
        ("0.0.0.0", {"127.0.0.1", "localhost", "::1", "[::1]"}),
        ("192.168.1.5", {"127.0.0.1", "localhost", "::1", "[::1]", "192.168.1.5"}),
    ],
)
def test_allowed_hosts_follow_bind_host(bind_host, expected):
    from dupfind.web.gate import allowed_hosts_for

    assert allowed_hosts_for(bind_host) == expected


def test_lan_bind_accepts_its_own_host(tmp_path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
        bind_host="192.168.1.5",
    )
    with make_web_client(app) as client:
        assert client.get("/api/meta", headers={"host": "192.168.1.5:8123"}).status_code == 200
        assert client.get("/api/meta", headers={"host": "192.168.1.6:8123"}).status_code == 403


# ---------------------------------------------------------------------------
# 错误体形状：契约错误码是 {detail:{code,message}}，前端必须能取出 message
# ---------------------------------------------------------------------------


def test_contract_error_body_is_object_with_code(tmp_path):
    """前端只认字符串 detail 时会把「报告已过期」显示成「请求失败（409）」。"""
    from dupfind.contracts import ContractError, ErrorCode
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )

    @app.get("/api/_boom")
    def boom():
        raise ContractError(ErrorCode.REPORT_EXPIRED, "报告已过期", {"freshness": "expired"})

    with make_web_client(app) as client:
        response = client.get("/api/_boom")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "report_expired"
    assert detail["message"] == "报告已过期"
    assert detail["current"] == {"freshness": "expired"}
