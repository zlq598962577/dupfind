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
from .web.__main__ import DEFAULT_HOST, DEFAULT_PORT, select_port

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


def main() -> int:
    ensure_data_dirs()
    preferred = _preferred_port()
    if _is_dupfind(preferred):
        webbrowser.open(f"http://{DEFAULT_HOST}:{preferred}")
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
