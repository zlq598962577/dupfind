"""端口可用性探测：Windows 上必须做独占判定。

发布门禁遗留项：旧实现用 ``SO_REUSEADDR`` 探测端口。Windows 的该选项允许
两个 socket 绑定同一地址（只要双方都设置了它），uvicorn 起服务时正是如此，
于是 ``bind`` 返回成功而端口实际被共享，单实例检测与 ``select_port`` 都失效。
这里锁住修复后的行为：已占用端口必须探测为不可用。
"""

from __future__ import annotations

import socket
import sys

import pytest

from dupfind.web.__main__ import port_available

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="SO_EXCLUSIVEADDRUSE 语义是 Windows 专有"
)

HOST = "127.0.0.1"


def _listening_socket(reuse_addr: bool = True) -> socket.socket:
    """模拟一个已占用端口的监听方；reuse_addr=True 即 uvicorn 的绑定方式。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if reuse_addr:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((HOST, 0))
    sock.listen(1)
    return sock


def _free_port() -> int:
    """取一个当前空闲端口：bind 后不 listen，关闭即释放（不产生 TIME_WAIT）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def test_port_available_rejects_port_shared_via_reuseaddr():
    """核心回归：占用方设了 SO_REUSEADDR 时，旧实现会误报可用。"""
    with _listening_socket(reuse_addr=True) as occupied:
        port = occupied.getsockname()[1]
        assert port_available(HOST, port) is False


def test_port_available_rejects_plain_listener():
    with _listening_socket(reuse_addr=False) as occupied:
        port = occupied.getsockname()[1]
        assert port_available(HOST, port) is False


def test_port_available_accepts_free_port():
    assert port_available(HOST, _free_port()) is True


def test_probe_does_not_reserve_port():
    """探测 socket 必须关闭并释放：随后 uvicorn 风格（SO_REUSEADDR）仍可绑定。"""
    port = _free_port()
    assert port_available(HOST, port) is True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((HOST, port))
        server.listen(1)
