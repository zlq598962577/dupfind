"""安装包启动器：单实例 + 打开浏览器。

普通用户双击图标，不应该看到一个命令行窗口，也不该重复启动第二个本地服务。
"""

from __future__ import annotations

import threading
import webbrowser

from .app_paths import ensure_data_dirs, reports_dir
from .web.__main__ import DEFAULT_HOST, DEFAULT_PORT, select_port


def _already_running(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((DEFAULT_HOST, port)) == 0


def open_browser_later(url: str, delay: float = 1.2) -> None:
    timer = threading.Timer(delay, lambda: webbrowser.open(url))
    timer.daemon = True
    timer.start()


def main() -> int:
    ensure_data_dirs()
    if _already_running(DEFAULT_PORT):
        webbrowser.open(f"http://{DEFAULT_HOST}:{DEFAULT_PORT}")
        return 0
    port = select_port(DEFAULT_HOST, DEFAULT_PORT)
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
