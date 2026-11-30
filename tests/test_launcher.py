"""安装包启动器：单实例探测必须覆盖非默认端口。

发布门禁发现：8123 被其他程序占用时，第一个实例起在 8124；旧逻辑第二次
双击只探测 8123，找不到已有实例，于是又启动一个服务。这里锁住修复后的
行为：正常双击扫描默认端口段，冒烟脚本用 ``DUPFIND_PORT`` 固定探测目标。
"""

from __future__ import annotations

import sys

import pytest

from dupfind import launcher

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


def _fake_probe(monkeypatch, answers):
    """替换 HTTP 探测；返回实际探测过的端口列表。"""
    calls: list[int] = []

    def fake(port: int) -> bool:
        calls.append(port)
        return answers(port)

    monkeypatch.setattr(launcher, "_is_dupfind", fake)
    return calls


def test_find_running_port_scans_default_range(monkeypatch):
    """8123 被占时实例起在 8124，第二次双击必须找到它。"""
    monkeypatch.delenv(launcher.PORT_ENV, raising=False)
    calls = _fake_probe(monkeypatch, lambda port: port == 8124)
    assert launcher.find_running_port(8123) == 8124
    assert calls == [8123, 8124]


def test_find_running_port_returns_none_after_full_scan(monkeypatch):
    monkeypatch.delenv(launcher.PORT_ENV, raising=False)
    calls = _fake_probe(monkeypatch, lambda port: False)
    assert launcher.find_running_port(8123) is None
    assert len(calls) == launcher.PORT_SCAN_RANGE


def test_find_running_port_honours_pinned_port(monkeypatch):
    """冒烟脚本用 DUPFIND_PORT 隔离：只探测指定端口，不扫全段。"""
    monkeypatch.setenv(launcher.PORT_ENV, "9000")
    calls = _fake_probe(monkeypatch, lambda port: port == 8124)
    assert launcher.find_running_port(9000) is None
    assert calls == [9000]


def test_find_running_port_pinned_port_reuses_instance(monkeypatch):
    monkeypatch.setenv(launcher.PORT_ENV, "9000")
    _fake_probe(monkeypatch, lambda port: port == 9000)
    assert launcher.find_running_port(9000) == 9000


def test_main_reuses_running_instance(monkeypatch):
    opened: list[str] = []
    started: list[object] = []
    monkeypatch.setattr(launcher, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(launcher, "find_running_port", lambda preferred: 8124)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr("dupfind.web.__main__.main", lambda argv=None: started.append(argv))
    assert launcher.main() == 0
    assert opened and opened[0].endswith(":8124")
    assert started == []


def test_web_main_help_renders_literal_percent(capsys):
    """argparse 会把 help 当 % 格式串；``%LOCALAPPDATA%`` 未转义时 --help 直接崩。"""
    from dupfind.web.__main__ import main as web_main

    with pytest.raises(SystemExit) as excinfo:
        web_main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "%LOCALAPPDATA%\\dupfind\\reports" in out


def test_main_starts_new_instance_when_none_running(monkeypatch):
    opened_later: list[str] = []
    started: list[object] = []
    monkeypatch.setattr(launcher, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(launcher, "find_running_port", lambda preferred: None)
    monkeypatch.setattr(launcher, "select_port", lambda host, port: 8123)
    monkeypatch.setattr(
        launcher, "open_browser_later", lambda url, delay=1.2: opened_later.append(url)
    )
    monkeypatch.setattr(
        "dupfind.web.__main__.main", lambda argv=None: started.append(argv) or 0
    )
    assert launcher.main() == 0
    assert opened_later and opened_later[0].endswith(":8123")
    assert started and "--port" in started[0]
