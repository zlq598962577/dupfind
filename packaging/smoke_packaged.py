"""打包产物冒烟：在隔离目录里安装 → 验证可执行 → 卸载。

安装包一旦坏了，用户看到的是「双击没反应」，而我们这边测试全绿。这个脚本
把「装得上、跑得起、卸得掉、单实例、无 Python 也能跑」变成可重复的检查。

用法：
    python packaging/smoke_packaged.py dist\\installer\\dupfind-0.1.0-setup.exe
    python packaging/smoke_packaged.py new-setup.exe --previous old-setup.exe   # 升级
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8123


def _run(
    command: list[str], timeout: int = 180, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )


def _install(installer: Path, target: Path) -> None:
    result = _run(
        [
            str(installer),
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            f"/DIR={target}",
        ]
    )
    if result.returncode != 0:
        raise SystemExit(f"安装失败（{result.returncode}）：{result.stderr or result.stdout}")


def _uninstall(target: Path) -> None:
    uninstaller = target / "unins000.exe"
    if not uninstaller.is_file():
        raise SystemExit(f"找不到卸载程序：{uninstaller}")
    _run([str(uninstaller), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])


def _check_cli(target: Path) -> str:
    exe = target / "dupfind-cli.exe"
    if not exe.is_file():
        raise SystemExit(f"安装目录里没有 dupfind-cli.exe：{target}")
    result = _run([str(exe), "version"], timeout=120)
    if result.returncode != 0:
        raise SystemExit(f"dupfind-cli.exe 无法运行：{result.stderr or result.stdout}")
    return (result.stdout or "").strip()


def _check_cli_without_python(target: Path) -> str:
    """PATH 里没有 Python，CLI 仍必须能跑：PyInstaller 自带解释器。

    这是发布门禁「无 Python 环境」的可自动化部分。只保留系统目录，模拟
    一台从未装过 Python 的普通用户机器。
    """
    exe = target / "dupfind-cli.exe"
    clean = {
        "PATH": os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32"),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
    }
    result = _run([str(exe), "version"], timeout=120, env=clean)
    if result.returncode != 0:
        raise SystemExit(
            "无 Python 环境下 dupfind-cli.exe 无法运行："
            f"{result.stderr or result.stdout}"
        )
    return (result.stdout or "").strip()


def _free_port(preferred: int = DEFAULT_PORT, span: int = 40) -> int:
    """找一个空闲端口。

    不能直接用 8123：本机可能正跑着一个真实的 dupfind，冒烟脚本会连到那个
    实例并「通过」，而刚打包的这个根本没起来。

    探测用 ``SO_EXCLUSIVEADDRUSE`` 独占绑定（仅 Windows 有该常量）。旧的
    ``SO_REUSEADDR`` 探测在占用方也设了该选项时（uvicorn 就是）会 bind 成功
    而实际共享端口，把「已被 dupfind 占用」误判成空闲，正是上面要避免的情形。
    """
    import socket

    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    for offset in range(span):
        candidate = preferred + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if exclusive is not None:
                sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise SystemExit(f"{preferred}-{preferred + span - 1} 没有空闲端口，无法冒烟")


def _start_server(target: Path, data_dir: Path, port: int) -> subprocess.Popen:
    """启动 GUI 版（不打开浏览器），返回进程。

    用独立端口 + 独立数据目录：既不会连到本机已有的实例，也不会往用户真实的
    %LOCALAPPDATA%\\dupfind 里写测试报告。
    """
    exe = target / "dupfind.exe"
    if not exe.is_file():
        raise SystemExit(f"安装目录里没有 dupfind.exe：{target}")
    return subprocess.Popen(
        [str(exe)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            **_env_without_browser(),
            "BROWSER": "echo",
            "LOCALAPPDATA": str(data_dir.parent),
            "DUPFIND_PORT": str(port),
        },
    )


def _stop_server(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _wait_meta(port: int, timeout: float = 30) -> None:
    url = f"http://127.0.0.1:{port}/api/meta"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(0.5)
    raise SystemExit(f"打包后的服务在 {timeout:g} 秒内没有响应 /api/meta（端口 {port}）")


def _check_server(target: Path, data_dir: Path) -> None:
    port = _free_port()
    process = _start_server(target, data_dir, port)
    try:
        _wait_meta(port, 30)
    finally:
        _stop_server(process)


def _check_single_instance(target: Path, data_dir: Path) -> None:
    """第二次启动必须复用已有实例并立即退出，不能再起一个服务。"""
    port = _free_port()
    first = _start_server(target, data_dir, port)
    try:
        _wait_meta(port, 30)
        second = _start_server(target, data_dir, port)
        try:
            code = second.wait(timeout=20)
        except subprocess.TimeoutExpired:
            second.kill()
            raise SystemExit("第二个实例 20 秒内没有退出：单实例机制失效")
        if code != 0:
            raise SystemExit(f"第二个实例退出码 {code}，期望 0（应复用已有实例）")
        _wait_meta(port, 5)
    finally:
        _stop_server(first)


def _env_without_browser() -> dict[str, str]:
    import os

    return {key: value for key, value in os.environ.items() if key != "BROWSER"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装包冒烟测试")
    parser.add_argument("installer", help="dupfind-*-setup.exe 的路径")
    parser.add_argument(
        "--previous",
        help="旧版本安装包；提供时先装旧版再升级，验证用户数据保留",
    )
    parser.add_argument("--keep", action="store_true", help="测试后保留安装目录")
    args = parser.parse_args(argv)

    installer = Path(args.installer).resolve()
    if not installer.is_file():
        raise SystemExit(f"安装包不存在：{installer}")

    target = Path(tempfile.mkdtemp(prefix="dupfind-smoke-")) / "app"
    data_root = target.parent
    upgrade_marker: Path | None = None
    if args.previous:
        previous = Path(args.previous).resolve()
        if not previous.is_file():
            raise SystemExit(f"旧版本安装包不存在：{previous}")
        print(f"[0/4] 先安装旧版本 {previous.name}")
        _install(previous, target)
        upgrade_marker = data_root / "dupfind" / "upgrade-marker.txt"
        upgrade_marker.parent.mkdir(parents=True, exist_ok=True)
        upgrade_marker.write_text("升级后必须保留", encoding="utf-8")
        print(f"      已写入用户数据标记：{upgrade_marker}")

    print(f"[1/4] 安装到 {target}")
    _install(installer, target)
    try:
        if upgrade_marker is not None and not upgrade_marker.is_file():
            raise SystemExit("升级后用户数据丢失")
        print("[2/4] 检查 dupfind-cli.exe（含无 Python 环境）")
        print(f"      {_check_cli(target)}")
        print(f"      无 Python PATH：{_check_cli_without_python(target)}")
        print("[3/4] 检查本地服务与单实例")
        _check_server(target, data_root / "data")
        _check_single_instance(target, data_root / "data")
        print("      /api/meta 200；第二次启动已退出")
    finally:
        if not args.keep:
            print("[4/4] 卸载")
            _uninstall(target)
            if upgrade_marker is not None and not upgrade_marker.is_file():
                raise SystemExit("卸载后用户数据被误删（应保留）")
            shutil.rmtree(data_root, ignore_errors=True)
            if target.exists():
                raise SystemExit(f"卸载后目录仍存在：{target}")
    print("冒烟通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
