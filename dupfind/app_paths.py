"""程序数据目录：安装包下所有可写文件都落在这里，不写安装目录。

Program Files 对标准用户只读，把报告/缓存/隔离区放在安装目录会让「无管理员
可启动」直接失败。``%LOCALAPPDATA%\\dupfind`` 是每个用户自己的可写位置。
"""

from __future__ import annotations

import ntpath
import os
from pathlib import Path

from .win32 import can_create_in_dir

APP_DIR_NAME = "dupfind"


def _local_appdata() -> Path:
    raw = os.environ.get("LOCALAPPDATA")
    if raw and raw.strip():
        return Path(raw)
    return Path.home() / "AppData" / "Local"


def data_dir() -> Path:
    return _local_appdata() / APP_DIR_NAME


def reports_dir() -> Path:
    return data_dir() / "reports"


def cache_path() -> Path:
    return data_dir() / "cache.json"


def ignore_path() -> Path:
    return data_dir() / "dupfind-ignore.json"


def log_dir() -> Path:
    return data_dir() / "logs"


def trash_dir_for(root: str) -> Path:
    """隔离区必须与扫描根同盘。

    优先放在扫描根下（``<root>\\_dupfind_trash``），标准用户对 C 盘根目录
    没有写权限，而扫描根通常是自己可写的数据盘。只有当 ``%LOCALAPPDATA%``
    恰好也在同一盘时才回退到那里 —— 跨卷隔离区会把「移动」变成复制+删除，
    既慢又失去了「原样放回」的语义，宁可报错让用户换位置。
    """
    letter = _volume_letter(root)
    primary = Path(ntpath.join(root, "_dupfind_trash"))
    fallback = data_dir() / "trash" / letter
    if _same_volume(primary, root) and _writable_parent(primary):
        return primary
    if _same_volume(fallback, root):
        return fallback
    raise ValueError(f"隔离区必须与扫描根同盘，但 {fallback} 不在 {letter}: 上")


def resolve_default_trash(root: str) -> str:
    """Web/CLI 的默认隔离区：老位置优先，不可写才换地方。

    老用户已经有 ``<盘符>:\\_dupfind_trash``，升级后必须还能找到里面的文件；
    只有盘符根写不进去（标准用户扫 C 盘）时才换到扫描根下或用户数据目录。
    这里只做可写性探测，不创建目录 —— 预览阶段不能有副作用。
    """
    drive, _ = ntpath.splitdrive(str(root))
    if not drive or not drive.endswith(":"):
        raise ValueError(f"无法从根路径推断盘符: {root}")
    legacy = ntpath.join(drive + "\\", "_dupfind_trash")
    if os.path.isdir(legacy):
        return legacy
    if _writable_parent(Path(legacy)):
        return legacy
    return str(trash_dir_for(root))


def _volume_letter(path: str | Path) -> str:
    drive, _ = ntpath.splitdrive(str(path))
    if len(drive) == 2 and drive[1] == ":":
        return drive[0].upper()
    raise ValueError(f"无法从路径推断盘符: {path}")


def _same_volume(path: str | Path, other: str | Path) -> bool:
    try:
        return _volume_letter(path) == _volume_letter(other)
    except ValueError:
        return False


def _writable_parent(path: Path) -> bool:
    """目录能否新建文件。

    ``os.access(dir, os.W_OK)`` 在 Windows 上只看只读属性，对目录几乎恒为
    True；而「建临时文件再删」会对着 ``C:\\`` 触发 UAC 弹窗把进程挂住。
    这里只查目录句柄的 ``FILE_ADD_FILE`` 权限，无副作用。
    """
    parent = path.parent
    if not parent.is_dir():
        return False
    return can_create_in_dir(str(parent))


def ensure_data_dirs() -> None:
    for path in (data_dir(), reports_dir(), log_dir()):
        path.mkdir(parents=True, exist_ok=True)
