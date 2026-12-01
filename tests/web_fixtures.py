"""Web 测试的统一入口：Host 与客户端标识必须和浏览器一致。

共享工厂把 Web 应用的**全部可变状态**都钉在 ``tmp_path``：

* 报告目录（``report_dir``）；
* 忽略清单（``ignore_path``）；
* 配置（``config``，默认空 ``Config()``，不读 CWD 的 ``dupfind.toml``）；
* 哈希缓存（``cache_path``，默认 ``tmp_path/hash-cache.json``）。

不这样做时，``ScanTaskManager`` 与 ``create_app`` 会按进程工作目录解析
默认值，测试会读写仓库根的 ``.dupfind-cache`` / ``dupfind.toml`` /
``dupfind-ignore.json``，跨机器与并行下不可复现。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dupfind.config import Config
    from dupfind.web.tasks import ScanTaskManager

WEB_BASE_URL = "http://127.0.0.1:8123"
WEB_CLIENT_HEADERS = {"X-Dupfind-Client": "web"}


def make_web_client(app: FastAPI, **kwargs: Any) -> TestClient:
    """浏览器等价客户端；``kwargs`` 透传给 ``TestClient``（如关闭异常抛出）。"""
    from fastapi.testclient import TestClient

    kwargs.setdefault("base_url", WEB_BASE_URL)
    kwargs.setdefault("headers", WEB_CLIENT_HEADERS)
    return TestClient(app, **kwargs)


def make_scan_manager(
    report_dir: Path,
    tmp_path: Path,
    *,
    config: Config | None = None,
    cache_path: Path | None = None,
) -> ScanTaskManager:
    """构造完全落在 ``tmp_path`` 的扫描管理器：空配置 + 显式缓存路径。"""
    from dupfind.config import Config
    from dupfind.web.tasks import ScanTaskManager

    return ScanTaskManager(
        Path(report_dir),
        config=config if config is not None else Config(),
        cache_path=Path(cache_path) if cache_path is not None else Path(tmp_path) / "hash-cache.json",
    )


def make_app(
    tmp_path: Path,
    *,
    report_dir: Path | None = None,
    config: Config | None = None,
    ignore_path: Path | str | None = None,
    cache_path: Path | None = None,
    bind_host: str = "127.0.0.1",
) -> FastAPI:
    """构造 Web 应用：报告目录、忽略清单、配置与缓存全部落在 ``tmp_path``。"""
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app

    tmp_path = Path(tmp_path)
    return create_app(
        manager=make_scan_manager(
            report_dir if report_dir is not None else tmp_path / "reports",
            tmp_path,
            config=config,
            cache_path=cache_path,
        ),
        disposal=DisposalTaskManager(),
        ignore_path=ignore_path if ignore_path is not None else tmp_path / "dupfind-ignore.json",
        bind_host=bind_host,
    )
