"""打包产物冒烟：在隔离目录里安装 → 验证可执行 → 卸载。

安装包一旦坏了，用户看到的是「双击没反应」，而我们这边测试全绿。这个脚本
把「装得上、跑得起、卸得掉」变成可重复的检查。

用法：
    python packaging/smoke_packaged.py dist\\installer\\dupfind-0.1.0-setup.exe
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8123


def _run(command: list[str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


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


def _check_server(target: Path) -> None:
    """启动 GUI 版并轮询 /api/meta；不打开浏览器。"""
    exe = target / "dupfind.exe"
    if not exe.is_file():
        raise SystemExit(f"安装目录里没有 dupfind.exe：{target}")
    process = subprocess.Popen(
        [str(exe)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**_env_without_browser(), "BROWSER": "echo"},
    )
    try:
        url = f"http://127.0.0.1:{DEFAULT_PORT}/api/meta"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=2) as response:
                    if response.status == 200:
                        return
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(0.5)
        raise SystemExit("打包后的服务在 30 秒内没有响应 /api/meta")
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def _env_without_browser() -> dict[str, str]:
    import os

    return {key: value for key, value in os.environ.items() if key != "BROWSER"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装包冒烟测试")
    parser.add_argument("installer", help="dupfind-*-setup.exe 的路径")
    parser.add_argument("--keep", action="store_true", help="测试后保留安装目录")
    args = parser.parse_args(argv)

    installer = Path(args.installer).resolve()
    if not installer.is_file():
        raise SystemExit(f"安装包不存在：{installer}")

    target = Path(tempfile.mkdtemp(prefix="dupfind-smoke-")) / "app"
    print(f"[1/4] 安装到 {target}")
    _install(installer, target)
    try:
        print("[2/4] 检查 dupfind-cli.exe")
        print(f"      {_check_cli(target)}")
        print("[3/4] 检查本地服务")
        _check_server(target)
        print("      /api/meta 200")
    finally:
        if not args.keep:
            print("[4/4] 卸载")
            _uninstall(target)
            shutil.rmtree(target.parent, ignore_errors=True)
            if target.exists():
                raise SystemExit(f"卸载后目录仍存在：{target}")
    print("冒烟通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
