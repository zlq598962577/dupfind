"""``/api/browse``：文件夹选择器的只读目录浏览。

普通用户不该手输路径。这里只做三件事：

* 列出一个目录下的**子目录**（不列文件），每个子目录标注「默认会跳过」；
* 拒绝 UNC、相对路径、``..``、扩展前缀与重解析点（junction 会把用户带到
  隔离区或系统目录之外）；
* 给盘符列表与常用位置（桌面/下载/文档/图片/视频），让首屏不用打字。

只读、零副作用：不建目录、不写文件、不跟随重解析点。
"""

from __future__ import annotations

import ntpath
import os
from typing import cast

from ..models import FILE_ATTRIBUTE_REPARSE_POINT
from ..protection import ProtectionPolicy, default_policy
from ..win32 import long_path

#: 单次最多返回多少个子目录；超出标记 ``truncated``，前端显示「加载更多」。
MAX_BROWSE_ENTRIES = 2000
#: 常用位置对应的环境变量，按用户熟悉的顺序排列。
KNOWN_PLACES: tuple[tuple[str, str], ...] = (
    ("桌面", "USERPROFILE\\Desktop"),
    ("下载", "USERPROFILE\\Downloads"),
    ("文档", "USERPROFILE\\Documents"),
    ("图片", "USERPROFILE\\Pictures"),
    ("视频", "USERPROFILE\\Videos"),
    ("音乐", "USERPROFILE\\Music"),
)
DRIVE_FIXED = 3
DRIVE_REMOVABLE = 2


class BrowseError(RuntimeError):
    """路径不是可浏览的本地目录。"""


def _validate_directory(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise BrowseError("路径为空")
    if text.startswith(("\\\\", "\\\\?\\", "\\\\.\\")):
        raise BrowseError(f"不接受 UNC/扩展前缀路径: {raw}")
    if "/" in text:
        raise BrowseError(f"必须使用反斜杠: {raw}")
    for part in text.split("\\"):
        if part == "..":
            raise BrowseError(f"路径包含 '..': {raw}")
    drive, _ = ntpath.splitdrive(text)
    if not drive or not drive.endswith(":"):
        raise BrowseError(f"必须是本地盘符绝对路径: {raw}")
    absolute = ntpath.normpath(ntpath.abspath(text))
    if not os.path.isdir(long_path(absolute)):
        raise BrowseError(f"不是目录: {raw}")
    return absolute


def _is_reparse(path: str) -> bool:
    try:
        info = os.lstat(long_path(path))
    except OSError:
        return True
    return bool(getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def _is_local_drive(letter: str) -> bool:
    """只放行固定盘与可移动盘；网络盘/光驱不参与（单卷定位）。"""
    try:
        import ctypes

        kind = ctypes.windll.kernel32.GetDriveTypeW(letter + ":\\")
    except (AttributeError, OSError):
        return True
    return kind in (DRIVE_FIXED, DRIVE_REMOVABLE)


def _volumes() -> list[dict[str, str]]:
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except (AttributeError, OSError):
        return []
    result: list[dict[str, str]] = []
    for index in range(26):
        if not mask & (1 << index):
            continue
        letter = chr(ord("A") + index)
        if _is_local_drive(letter):
            result.append({"label": f"{letter}:", "path": f"{letter}:\\"})
    return result


def _places() -> list[dict[str, str]]:
    profile = os.environ.get("USERPROFILE", "").strip()
    if not profile:
        return []
    result: list[dict[str, str]] = []
    for label, relative in KNOWN_PLACES:
        parts = relative.split("\\")[1:]
        if not parts:
            continue
        raw = os.path.join(profile, *parts)
        if os.path.isdir(long_path(raw)):
            result.append({"label": label, "path": ntpath.normpath(raw)})
    return result


def policy_scan_skip(policy: ProtectionPolicy, path: str) -> bool:
    """``path`` 自身是否位于「默认不扫描」的子树内（与扫描同一判定）。"""
    return policy.scan_skip_reason(path) is not None


def _skip_reason(policy: ProtectionPolicy, path: str, name: str) -> str | None:
    """目录的跳过原因：保护性跳过（Temp）或配置里的目录黑名单。"""
    reason = policy.scan_skip_reason(path)
    if reason is not None:
        return reason
    lowered = name.lower()
    from ..config import ANY_LEVEL_DIRS

    if lowered in {item.lower() for item in ANY_LEVEL_DIRS}:
        return f"默认跳过({name})"
    return None


def browse(
    path: str | None = None,
    *,
    limit: int = MAX_BROWSE_ENTRIES,
    policy: ProtectionPolicy | None = None,
) -> dict[str, object]:
    """列出 ``path`` 的子目录；``path`` 省略时返回盘符与常用位置。

    「默认会跳过」与扫描的目录黑名单同源（``config.ANY_LEVEL_DIRS`` +
    保护性跳过），用户在选文件夹时就能看到哪些不会进扫描。
    """
    active = policy if policy is not None else default_policy()
    if not path:
        return {
            "path": None,
            "parent": None,
            "volumes": _volumes(),
            "places": _places(),
            "directories": [],
            "truncated": False,
        }
    absolute = _validate_directory(path)
    drive, rest = ntpath.splitdrive(absolute)
    # 与扫描同一条例外：用户已经把浏览位置放进跳过目录（例如 Temp 下某个
    # 文件夹）时，不再把它的子目录全标成「默认会跳过」—— 用户明确想看这里。
    inside_skip = policy_scan_skip(active, absolute)
    entries: list[dict[str, object]] = []
    truncated = False
    try:
        with os.scandir(long_path(absolute)) as iterator:
            for entry in iterator:
                if len(entries) >= max(1, int(limit)):
                    truncated = True
                    break
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                # entry.path 来自 os.scandir(long_path(...))，带 ``\\?\`` 扩展
                # 前缀；原样返回会让客户端下一次请求被 _validate_directory
                # 拒绝（422），所有调用方都得自己做字符串拼接。
                target = ntpath.join(absolute, entry.name)
                # junction/符号链接会把用户带到目录之外（隔离区、系统目录），
                # 既不列出也不允许继续下钻。
                if _is_reparse(target):
                    continue
                # 「默认会跳过」必须与扫描的**目录黑名单**同源（.git/node_modules
                # 等），而不只是 Temp：用户在选文件夹时就该看到哪些不会进扫描。
                skip = None if inside_skip else _skip_reason(active, target, entry.name)
                entries.append(
                    {
                        "name": entry.name,
                        "path": target,
                        "skipped": skip is not None,
                        "skipReason": skip,
                    }
                )
    except PermissionError as exc:
        raise BrowseError(f"无权读取目录: {absolute}") from exc
    except OSError as exc:
        raise BrowseError(f"无法读取目录: {absolute}") from exc
    entries.sort(key=lambda item: cast(str, item["name"]).lower())
    parent_text = ntpath.dirname(absolute.rstrip("\\"))
    # 盘符根（F:\）的 dirname 是 "F:"：它是相对盘符路径，不是可浏览目录，
    # 回传会被 abspath 解析成服务进程的当前目录。契约上盘符根没有上一级。
    parent: str | None = (
        None
        if not ntpath.isabs(parent_text) or ntpath.normcase(parent_text) == ntpath.normcase(absolute)
        else parent_text
    )
    return {
        "path": absolute,
        "drive": drive,
        "parent": parent,
        "volumes": _volumes(),
        "places": _places(),
        "directories": entries,
        "truncated": truncated,
    }


__all__ = ["BrowseError", "MAX_BROWSE_ENTRIES", "browse"]
