"""程序数据目录：安装包下所有可写文件都落在这里，不写安装目录。

Program Files 对标准用户只读，把报告/缓存/隔离区放在安装目录会让「无管理员
可启动」直接失败。``%LOCALAPPDATA%\\dupfind`` 是每个用户自己的可写位置。
"""

from __future__ import annotations

import ntpath
import os
from pathlib import Path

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
    probe = path.parent
    try:
        return os.access(probe, os.W_OK)
    except OSError:
        return False


def ensure_data_dirs() -> None:
    for path in (data_dir(), reports_dir(), log_dir()):
        path.mkdir(parents=True, exist_ok=True)
