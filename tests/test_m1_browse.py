"""M1-5 后端：``/api/browse`` 文件夹选择器。

只列子目录、标注「默认会跳过」、拒绝 UNC/相对/``..``/重解析点。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    for name in ("照片", "文档", "node_modules"):
        (root / name).mkdir(parents=True)
    (root / "a.jpg").write_bytes(b"x")
    return root


def test_browse_lists_only_directories(tmp_path, tree):
    from dupfind.web.browse import browse

    body = browse(str(tree))
    names = {item["name"] for item in body["directories"]}
    assert names == {"照片", "文档", "node_modules"}
    assert all(item["path"] for item in body["directories"])
    assert body["truncated"] is False
    assert body["parent"]


def test_browse_marks_default_skipped_directories(tmp_path, tree):
    """每行要标「默认会跳过」：用户在选文件夹时就该知道哪些不会进扫描。

    测试目录本身常在 %TEMP% 下，而扫描对「根就在跳过目录里」有例外，
    所以这里显式给一个没有扫描跳过项的策略，隔离出黑名单标注本身。
    """
    from dupfind.protection import ProtectionPolicy
    from dupfind.web.browse import browse

    policy = ProtectionPolicy(scan_skip=(), soft=())
    body = browse(str(tree), policy=policy)
    by_name = {item["name"]: item for item in body["directories"]}
    assert by_name["node_modules"]["skipped"] is True
    assert by_name["照片"]["skipped"] is False


def test_browse_without_path_returns_volumes_and_places():
    from dupfind.web.browse import browse

    body = browse(None)
    assert body["path"] is None
    assert isinstance(body["volumes"], list)
    assert isinstance(body["places"], list)


def test_browse_drive_root_has_no_parent(tmp_path):
    """盘符根的 dirname 是 "F:"（相对盘符路径），回传会被解析成服务 cwd。

    契约：盘符根没有可浏览的上一级，parent 必须是 null。否则「上一级」会
    把用户带进服务进程的工作目录，而不是盘符列表。
    """
    from dupfind.web.browse import browse

    root = tmp_path.drive + "\\"
    body = browse(root)
    assert body["path"] == root
    assert body["parent"] is None


def test_browse_entry_paths_are_browsable(tree):
    """``directories[].path`` 必须能原样回传，不能带 ``\\\\?\\`` 扩展前缀。

    ``os.scandir(long_path(...))`` 的 ``entry.path`` 带前缀，直接返回会让
    下一次 ``/api/browse`` 请求 422，所有客户端都只能自己拼字符串绕过。
    """
    from dupfind.web.browse import browse

    for item in browse(str(tree))["directories"]:
        assert not item["path"].startswith("\\\\?\\")
        again = browse(item["path"])
        assert again["path"] == item["path"]


def test_browse_truncates(tmp_path, tree):
    from dupfind.web.browse import browse

    body = browse(str(tree), limit=1)
    assert body["truncated"] is True
    assert len(body["directories"]) == 1


@pytest.mark.parametrize(
    "path",
    [r"\\server\share", "relative\\dir", r"C:\Windows\..\Windows\System32", r"\\?\C:\Windows"],
)
def test_browse_rejects_unsafe_paths(path):
    from dupfind.web.browse import BrowseError, browse

    with pytest.raises(BrowseError):
        browse(path)


def test_browse_rejects_missing_directory(tmp_path):
    from dupfind.web.browse import BrowseError, browse

    with pytest.raises(BrowseError):
        browse(str(tmp_path / "nope"))


def test_browse_endpoint(client, tree):
    response = client.get("/api/browse", params={"path": str(tree)})
    assert response.status_code == 200, response.text
    assert {item["name"] for item in response.json()["directories"]} == {"照片", "文档", "node_modules"}


def test_browse_endpoint_rejects_bad_path(client):
    response = client.get("/api/browse", params={"path": "relative"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "config_invalid"


def test_browse_endpoint_drive_root_parent_is_null(client, tmp_path):
    root = tmp_path.drive + "\\"
    response = client.get("/api/browse", params={"path": root})
    assert response.status_code == 200, response.text
    assert response.json()["parent"] is None


@pytest.fixture
def client(tmp_path: Path, web_client):
    from dupfind.web.disposal import DisposalTaskManager
    from dupfind.web.server import create_app
    from dupfind.web.tasks import ScanTaskManager

    app = create_app(
        manager=ScanTaskManager(tmp_path / "reports"),
        disposal=DisposalTaskManager(),
        ignore_path=tmp_path / "dupfind-ignore.json",
    )
    return web_client(app)
