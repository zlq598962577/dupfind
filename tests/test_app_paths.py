"""程序数据目录与启动器。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dupfind import app_paths

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


@pytest.fixture
def local_appdata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path


def test_data_dir_lives_under_local_appdata(local_appdata: Path):
    assert app_paths.data_dir() == local_appdata / "dupfind"
    assert app_paths.reports_dir() == local_appdata / "dupfind" / "reports"
    assert app_paths.ignore_path() == local_appdata / "dupfind" / "dupfind-ignore.json"


def test_ensure_data_dirs_creates_layout(local_appdata: Path):
    app_paths.ensure_data_dirs()
    for path in (app_paths.data_dir(), app_paths.reports_dir(), app_paths.log_dir()):
        assert path.is_dir()


def test_trash_dir_prefers_scan_root(tmp_path: Path, local_appdata: Path):
    root = tmp_path / "data"
    root.mkdir()
    assert app_paths.trash_dir_for(str(root)) == root / "_dupfind_trash"


def test_trash_dir_falls_back_to_same_volume_appdata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(app_paths, "_writable_parent", lambda path: False)
    letter = app_paths._volume_letter(str(root))
    assert app_paths.trash_dir_for(str(root)) == app_paths.data_dir() / "trash" / letter


def test_trash_dir_refuses_cross_volume(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\someone\AppData\Local")
    monkeypatch.setattr(app_paths, "_writable_parent", lambda path: False)
    with pytest.raises(ValueError):
        app_paths.trash_dir_for(r"F:\data")


def test_volume_letter_rejects_unc():
    with pytest.raises(ValueError):
        app_paths.trash_dir_for(r"\\server\share\data")


def test_launcher_reuses_running_instance(monkeypatch):
    from dupfind import launcher

    opened: list[str] = []
    monkeypatch.setattr(launcher, "_is_dupfind", lambda port: True)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url))
    assert launcher.main() == 0
    assert opened and opened[0].startswith("http://127.0.0.1")


def test_launcher_ignores_foreign_service_on_default_port(monkeypatch):
    """8123 被别的程序占用时不能当成「dupfind 已在运行」。"""
    import http.server
    import threading

    from dupfind import launcher

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"hello":"not dupfind"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 8123), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert launcher._is_dupfind(8123) is False
    finally:
        server.shutdown()
        server.server_close()


def test_launcher_recognises_dupfind_meta(monkeypatch):
    from dupfind import launcher

    class _Response:
        status = 200

        def read(self, _limit):
            return b'{"version": "0.1.0", "volumes": ["C:\\\\"]}'

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(launcher.urllib.request, "urlopen", lambda request, timeout: _Response())
    assert launcher._is_dupfind(8123) is True


def test_quit_endpoint_requests_shutdown(tmp_path: Path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    stopped: list[bool] = []
    app.state.shutdown = lambda: stopped.append(True)
    with make_web_client(app) as client:
        response = client.post("/api/quit", json={})
    assert response.status_code == 200
    assert response.json()["stopping"] is True


def test_quit_endpoint_reports_unsupported(tmp_path: Path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    with make_web_client(app) as client:
        body = client.post("/api/quit", json={}).json()
    assert body["stopping"] is False


def test_quit_endpoint_requires_client_header(tmp_path: Path):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager
    from web_fixtures import make_web_client

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    with make_web_client(app) as client:
        response = client.post("/api/quit", json={}, headers={"X-Dupfind-Client": ""})
    assert response.status_code == 403
