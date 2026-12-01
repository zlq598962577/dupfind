"""启动入口：``python -m dupfind.web --port 8123``。"""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8123
PORT_SCAN_RANGE = 20


#: Windows 上独占绑定的选项；其他平台没有这个常量（见 port_available）。
_SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)


def port_available(host: str, port: int) -> bool:
    """端口能否由本程序独占使用。

    Windows 的 ``SO_REUSEADDR`` 语义与 Unix 不同：两个 socket 都设置了它时，
    可以同时 bind 同一个地址——uvicorn 起服务正是这么绑的。用它探测会得到
    「bind 成功但端口已被共享」的假阳性，单实例检测因此失效。这里改用
    ``SO_EXCLUSIVEADDRUSE``：它必须在 ``bind()`` 之前设置，且不能与
    ``SO_REUSEADDR`` 同时设置（两者冲突会抛 WinError 10022）。其他平台没有
    该常量，退回 ``SO_REUSEADDR``：Unix 上它只允许跨 TIME_WAIT 复用，不会
    放行第二个活动监听者，语义正是「探测端口是否可用」需要的。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if _SO_EXCLUSIVEADDRUSE is not None:
            sock.setsockopt(socket.SOL_SOCKET, _SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def select_port(host: str, preferred: int) -> int | None:
    for offset in range(PORT_SCAN_RANGE):
        candidate = preferred + offset
        if port_available(host, candidate):
            if offset:
                print(f"端口 {preferred} 已被占用，改用 {candidate}（不会影响已有服务）。")
            return candidate
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dupfind-web", description="dupfind 本地可视化界面（扫描、处置与还原）"
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址，默认 {DEFAULT_HOST}")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口，默认 {DEFAULT_PORT}")
    parser.add_argument(
        "--report-dir",
        default="",
        # argparse 会用 % 做 help 格式化（%(prog)s 等），字面 % 必须写成 %%
        help="扫描报告目录，默认 %%LOCALAPPDATA%%\\dupfind\\reports（开发时退回工作目录）",
    )
    args = parser.parse_args(argv)

    try:
        import uvicorn  # noqa: PLC0415

        from .server import create_app  # noqa: PLC0415
        from .tasks import ScanTaskManager  # noqa: PLC0415
    except ImportError as exc:
        print(f"缺少 Web 依赖: {exc}\n请先安装: pip install 'dupfind[web]'", file=sys.stderr)
        return 2

    port = select_port(args.host, args.port)
    if port is None:
        print(f"端口 {args.port}-{args.port + PORT_SCAN_RANGE - 1} 均不可用，请用 --port 指定其他端口。", file=sys.stderr)
        return 2

    report_dir = Path(args.report_dir) if args.report_dir else _default_report_dir()
    app = create_app(ScanTaskManager(report_dir), bind_host=args.host)
    print(f"dupfind web 启动中：http://{args.host}:{port}")
    print(f"报告目录：{report_dir}")
    print(
        "处置的文件先移入同盘隔离区（默认 <盘符>:\\_dupfind_trash，"
        "盘符根不可写时自动回退），清空隔离区后才真正释放空间。"
    )
    config = uvicorn.Config(app, host=args.host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    app.state.shutdown = lambda: setattr(server, "should_exit", True)
    server.run()
    return 0


def _default_report_dir() -> Path:
    """安装包下写到用户数据目录；源码运行时保持旧行为，避免测试污染用户目录。"""
    from ..app_paths import reports_dir

    try:
        directory = reports_dir()
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    except OSError:
        return Path.cwd() / "dupfind-reports"


if __name__ == "__main__":
    raise SystemExit(main())
