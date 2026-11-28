"""Web 测试的统一入口：Host 与客户端标识必须和浏览器一致。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

WEB_BASE_URL = "http://127.0.0.1:8123"
WEB_CLIENT_HEADERS = {"X-Dupfind-Client": "web"}


def make_web_client(app: FastAPI) -> TestClient:
    from fastapi.testclient import TestClient

    return TestClient(app, base_url=WEB_BASE_URL, headers=WEB_CLIENT_HEADERS)
