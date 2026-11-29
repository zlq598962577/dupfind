"""``/api/reveal``：在资源管理器中定位结果里的文件。

只允许 ``explorer /select,<path>``，不启动文件本身、不接受任意路径：

* 路径必须是本地盘符绝对路径，且必须属于**当前结果**（报告的某组文件）；
* 规约后（``safety.canonical``）必须仍在报告的扫描根下；
* 用 ``subprocess`` 以参数列表启动，不经过 shell，路径里的 ``&``/``|`` 不会被解释。

「用默认程序打开文件」明确不做：那等于给本地 API 一个任意程序执行入口。
"""

from __future__ import annotations

import ntpath
import os
import subprocess
import sys

from ..report import ReportDocument
from ..safety import canonical


def _path_key(path: str) -> str:
    """与 contracts.report_path_key 同口径的声明路径键（纯字符串，不访问磁盘）。"""
    return os.path.normcase(os.path.abspath(path))


class RevealError(RuntimeError):
    """路径不属于当前结果，或无法定位。"""


def _inside_root(path: str, root: str) -> bool:
    try:
        key = canonical(path)
        root_key = canonical(root)
    except (OSError, ValueError):
        return False
    return key == root_key or key.startswith(root_key.rstrip("\\") + "\\")


def validate_reveal_path(document: ReportDocument, path: str) -> str:
    """校验并返回规约前的绝对路径；不合法直接抛 :class:`RevealError`。

    只认报告里出现过的文件：本地 API 不能变成「打开任意路径」的入口，
    否则一个恶意页面可以借它探测/弹出任意目录（门禁之外的第二道）。
    """
    if not isinstance(path, str) or not path.strip():
        raise RevealError("路径为空")
    text = path.strip()
    if text.startswith(("\\\\", "\\\\?\\", "\\\\.\\")):
        raise RevealError(f"不接受 UNC/扩展前缀路径: {path}")
    if "/" in text:
        raise RevealError(f"必须使用反斜杠: {path}")
    drive, _ = ntpath.splitdrive(text)
    if not drive or not drive.endswith(":"):
        raise RevealError(f"必须是本地盘符绝对路径: {path}")
    if any(part in ("", ".", "..") for part in text.split("\\")[1:]):
        raise RevealError(f"路径含空段或 '.'/'..': {path}")
    absolute = ntpath.abspath(text)
    known = {_path_key(item.path) for group in document.groups for item in group.files}
    if _path_key(absolute) not in known:
        raise RevealError(f"路径不属于当前结果: {path}")
    if not _inside_root(absolute, document.root):
        raise RevealError(f"路径不在扫描根下: {path}")
    if not os.path.exists(absolute):
        raise RevealError(f"文件已不存在: {path}")
    return absolute


def reveal(document: ReportDocument, path: str) -> str:
    """在资源管理器中选中文件；返回实际执行的绝对路径。"""
    target = validate_reveal_path(document, path)
    if sys.platform != "win32":  # pragma: no cover - 项目仅支持 Windows
        raise RevealError("仅支持 Windows")
    try:
        # 参数列表 + 不经过 shell：路径里的 & | > 不会被当成命令分隔符。
        # explorer 对 /select, 的返回码不可靠（成功也常返回 1），这里只看能否启动。
        subprocess.Popen(["explorer", f"/select,{target}"], close_fds=True)
    except OSError as exc:
        raise RevealError(f"无法启动资源管理器: {exc}") from exc
    return target


__all__ = ["RevealError", "reveal", "validate_reveal_path"]
