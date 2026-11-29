"""本地 API 门禁：Host/Origin 白名单、客户端标识、服务端预置计划。

浏览器打开的任何网页都能向 ``127.0.0.1:8123`` 发请求。没有门禁时，一个恶意
页面可以借 DNS rebinding 或简单表单提交调用 ``/api/empty``，把隔离区清空。
这里用三层便宜的检查挡住它：

* **Host 白名单**：只接受 loopback 主机名，挡住 rebinding；
* **Origin 白名单**：浏览器跨站请求必带 Origin，非白名单直接拒绝；
* **自定义头**：``X-Dupfind-Client`` 属于非简单头，跨站请求必须先过 CORS
  预检，而本服务不返回 CORS 头，于是预检失败、请求根本发不出去。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from fastapi.responses import JSONResponse

from ..contracts import PLAN_TOKEN_TTL_SECONDS, PlanToken

CLIENT_HEADER = "X-Dupfind-Client"
CLIENT_VALUE = "web"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
GATE_MAX_PLANS = 32
_MUTATION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class GateRejected(Exception):
    """请求未通过门禁。``status`` 固定为 403，不占用契约错误码表。"""

    def __init__(self, message: str) -> None:
        self.status = 403
        self.message = str(message)
        super().__init__(self.message)

    @property
    def body(self) -> dict[str, object]:
        return {"detail": self.message}


def _hostname(host_header: str) -> str:
    text = (host_header or "").strip().lower()
    if text.startswith("["):
        end = text.find("]")
        return text[: end + 1] if end > 0 else text
    return text.rsplit(":", 1)[0] if text.count(":") == 1 else text


def _origin_host(origin: str) -> str:
    text = (origin or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    return _hostname(text)


def check_host(host_header: str, allowed: frozenset[str] = LOOPBACK_HOSTS) -> None:
    if _hostname(host_header) not in allowed:
        raise GateRejected(f"拒绝非本机 Host: {host_header or '(空)'}")


def check_origin(origin: str | None, allowed: frozenset[str] = LOOPBACK_HOSTS) -> None:
    # 同源 GET/导航不带 Origin；带了就必须是白名单，否则是跨站调用。
    if origin is None or not origin.strip():
        return
    if _origin_host(origin) not in allowed:
        raise GateRejected(f"拒绝跨站 Origin: {origin}")


def check_client_header(headers: Mapping[str, str]) -> None:
    value = ""
    for key, item in headers.items():
        if key.lower() == CLIENT_HEADER.lower():
            value = item
            break
    if value.strip().lower() != CLIENT_VALUE:
        raise GateRejected(f"缺少 {CLIENT_HEADER}: {CLIENT_VALUE} 请求头")


def check_request(
    method: str,
    headers: Mapping[str, str],
    *,
    allowed_hosts: frozenset[str] = LOOPBACK_HOSTS,
) -> None:
    check_host(headers.get("host", ""), allowed_hosts)
    if method.upper() in _MUTATION_METHODS:
        check_origin(headers.get("origin"), allowed_hosts)
        check_client_header(headers)


def gate_error_response(exc: GateRejected) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.body)


def allowed_hosts_for(bind_host: str) -> frozenset[str]:
    """按实际监听地址放行 Host。

    只写死 loopback 会让 ``--host 192.168.1.5`` 启动后所有请求都 403：
    用户显式指定了监听地址，就该接受指向该地址的 Host。
    """
    text = (bind_host or "").strip().lower()
    if text in ("", "0.0.0.0", "::", "*"):
        # 监听全部网卡时仍只放行本机名：局域网访问请显式写 IP
        return LOOPBACK_HOSTS
    return LOOPBACK_HOSTS | {text}


@dataclass(slots=True)
class PreparedPlan:
    """预览时冻结的执行上下文；执行只认这里的内容，不再回读请求体。

    计划令牌只绑定「哪些组、保留谁、移走谁、报告是谁、策略是什么」；
    隔离区、最小可节省、内容复核开关这些执行选项不参与令牌摘要（见
    ``docs/contracts-v0.2.md`` §14 第 21 条），因此必须由这里绑定，
    并以 ``plan_id`` 而不是 ``digest`` 定位 —— 两份字段相同但隔离区不同的
    预览可以有同一个 digest，安全边界是这份存储。
    """

    token: PlanToken
    report_path: str
    trash_dir: str
    keep_mode: str
    min_savings: int
    verify_content: bool
    group_ids: tuple[int, ...]
    ignore_dirs: tuple[str, ...] = ()
    #: 预览时用的忽略清单快照；执行端按它重建计划，保证「预览=执行」
    ignore: object = None
    sample_size: int = 0
    plan_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = 0.0
    expires_at: float = 0.0

    @property
    def digest(self) -> str:
        return self.token.digest

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


@dataclass(slots=True)
class PreparedRestore:
    """预览时冻结的还原上下文。

    ``RestoreToken`` 绑定报告身份、隔离区指纹、所选 manifest 签名与组集合；
    这里再绑定「用哪个冲突策略、是否 dry-run、执行范围属于哪份报告」，
    执行端只验证与执行，不再从请求体推导。
    """

    token: object  # RestoreToken（避免 gate 反向依赖 restore 的运行时导入）
    trash: str
    report_path: str
    on_conflict: str
    group_ids: tuple[int, ...]
    dry_run: bool = False
    restore_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = 0.0
    expires_at: float = 0.0

    @property
    def digest(self) -> str:
        return self.token.digest  # type: ignore[attr-defined]

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


class _ExpiringStore:
    """进程内「预览令牌」存储：TTL 与容量双重上限，满了淘汰最早的一份。

    apply 与 restore 共用同一套生命周期语义（``claim`` 原子作废、``restore``
    回存不续期），只有载荷类型不同。
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = PLAN_TOKEN_TTL_SECONDS,
        max_entries: int = GATE_MAX_PLANS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = int(ttl_seconds)
        self._max = int(max_entries)
        self._clock = clock
        self._plans: dict[str, object] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(item: object) -> str:
        raise NotImplementedError

    def __len__(self) -> int:
        with self._lock:
            return len(self._plans)

    def put(self, plan):
        now = self._clock()
        plan.created_at = now
        plan.expires_at = now + self._ttl
        with self._lock:
            self._prune(now)
            while len(self._plans) >= self._max:
                oldest = min(self._plans.values(), key=lambda item: item.created_at)  # type: ignore[attr-defined]
                self._plans.pop(self._key(oldest), None)
            self._plans[self._key(plan)] = plan
        return plan

    def restore(self, plan) -> bool:
        """把被 ``claim`` 取走、但最终没能起线程的令牌放回去，**不重置 TTL**。

        不能复用 :meth:`put`：那会把 ``expires_at`` 重置成「从现在起再
        TTL」，让一份快过期的令牌凭空续命，违反「预览后 TTL 过期」；容量
        已满时还会按新的 ``created_at`` 参与淘汰，把别人的令牌挤掉。这里
        原样放回；若它已过期或位置被新令牌占用，直接丢弃并返回 False。
        """
        now = self._clock()
        if plan.expired(now):
            return False
        with self._lock:
            if len(self._plans) >= self._max:
                return False
            self._plans[self._key(plan)] = plan
        return True

    def get(self, plan_id: str):
        now = self._clock()
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                return None
            if plan.expired(now):  # type: ignore[attr-defined]
                self._plans.pop(plan_id, None)
                return None
            return plan

    def claim(self, plan_id: str):
        """原子地「占用并作废」令牌；同一份令牌只能被执行一次。

        双击「移入隔离区」会并发发出两个执行请求。若先 ``get`` 再在成功启动
        后才 ``drop``，两个请求可能都通过检查，然后两个线程抢同一个隔离区锁 ——
        后一个报 ``trash_busy``，用户却已经看到两次「已开始」。在锁内取出并
        删除，保证只有一个请求能拿到。

        只在**所有校验通过、即将起线程**时调用：校验失败（例如缺 ``confirm``）
        时令牌必须还在，用户补上确认后应当能直接重试，而不是被迫重新预览。
        """
        now = self._clock()
        with self._lock:
            plan = self._plans.pop(plan_id, None)
            if plan is None or plan.expired(now):  # type: ignore[attr-defined]
                return None
            return plan

    def drop(self, plan_id: str) -> None:
        with self._lock:
            self._plans.pop(plan_id, None)

    def clear(self) -> None:
        with self._lock:
            self._plans.clear()

    def _prune(self, now: float) -> None:
        for plan_id in [key for key, item in self._plans.items() if item.expired(now)]:  # type: ignore[attr-defined]
            self._plans.pop(plan_id, None)


class PreparedPlanStore(_ExpiringStore):
    @staticmethod
    def _key(item: object) -> str:
        return item.plan_id  # type: ignore[attr-defined]


class PreparedRestoreStore(_ExpiringStore):
    @staticmethod
    def _key(item: object) -> str:
        return item.restore_id  # type: ignore[attr-defined]
