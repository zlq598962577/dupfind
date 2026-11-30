"""安装包启动器：单实例 + 打开浏览器。

普通用户双击图标，不应该看到一个命令行窗口，也不该重复启动第二个本地服务。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import webbrowser

from .app_paths import ensure_data_dirs, reports_dir
from .web.__main__ import DEFAULT_HOST, DEFAULT_PORT, PORT_SCAN_RANGE, select_port

#: 端口被别的程序占用是常态（8123 被各种开发服务器用）。只连得上不算
#: 「dupfind 已在运行」—— 必须能从 /api/meta 读到 dupfind 的版本号。
PROBE_TIMEOUT = 0.8
#: 打包冒烟要指定端口，否则会连到本机已有的实例上。
PORT_ENV = "DUPFIND_PORT"


def _preferred_port() -> int:
    raw = os.environ.get(PORT_ENV, "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_PORT


def _is_dupfind(port: int) -> bool:
    url = f"http://{DEFAULT_HOST}:{port}/api/meta"
    request = urllib.request.Request(url, headers={"X-Dupfind-Client": "web"})
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read(64 * 1024).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return isinstance(payload, dict) and "version" in payload and "volumes" in payload


def open_browser_later(url: str, delay: float = 1.2) -> None:
    timer = threading.Timer(delay, lambda: webbrowser.open(url))
    timer.daemon = True
    timer.start()


def find_running_port(preferred: int) -> int | None:
    """返回已在运行的 dupfind 端口；没有则返回 None。

    显式设置了 ``DUPFIND_PORT``（打包冒烟/自动化）时只认这个端口，避免误连
    用户机器上别的实例。正常双击启动时扫描默认端口及后续 20 个端口：第一个
    实例可能因为 8123 被占用而起在 8124，第二次双击必须能找到它，否则会
    启动第二个服务，违反单实例承诺。
    """
    if os.environ.get(PORT_ENV, "").strip().isdigit():
        return preferred if _is_dupfind(preferred) else None
    for offset in range(PORT_SCAN_RANGE):
        candidate = preferred + offset
        if _is_dupfind(candidate):
            return candidate
    return None


def main() -> int:
    ensure_data_dirs()
    preferred = _preferred_port()
    running = find_running_port(preferred)
    if running is not None:
        webbrowser.open(f"http://{DEFAULT_HOST}:{running}")
        return 0
    port = select_port(DEFAULT_HOST, preferred)
    if port is None:
        print("端口都被占用，无法启动 dupfind。")
        return 2
    url = f"http://{DEFAULT_HOST}:{port}"
    open_browser_later(url)
    from .web.__main__ import main as web_main

    argv = ["--host", DEFAULT_HOST, "--port", str(port), "--report-dir", str(reports_dir())]
    return web_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
