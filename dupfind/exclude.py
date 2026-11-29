"""排除规则：目录黑名单、文件级过滤与用户追加 glob。

每条规则命中都带一个**稳定分类码**（``EXCLUSION_*``）。报告里的「这次扫描
跳过了什么」按分类码聚合，前端据此给一句人话；把中文文本当协议会让改文案
变成改接口。``dir_reason`` / ``file_reason`` 仍返回人类可读文本，供 CLI 逐条
打印与旧调用方使用。
"""

from __future__ import annotations

import fnmatch
import ntpath
import os
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .ignore import IgnoreList
from .models import FILE_ATTRIBUTE_HIDDEN, FILE_ATTRIBUTE_SYSTEM
from .protection import ProtectionPolicy
from .safety import canonical

#: 排除分类码。字符串一旦写进报告就不要再改；新增只能追加。
EXCLUSION_SYSTEM_DIR = "system_dir"
EXCLUSION_DIR_NAME = "dir_name"
EXCLUSION_GLOB = "glob"
EXCLUSION_IGNORE_DIR = "ignore_dir"
EXCLUSION_HIDDEN_SYSTEM = "hidden_system"
EXCLUSION_EXTENSION = "extension"
EXCLUSION_ROOT_FILE = "root_file"
EXCLUSION_REPARSE = "reparse_point"
EXCLUSION_TOO_SMALL = "too_small"
EXCLUSION_MAX_DEPTH = "max_depth"
EXCLUSION_PROTECTED_SKIP = "protected_skip"

#: 分类码 -> (人话标签, 作用对象)。``kind`` 决定报告里 files/bytes 是否可知：
#: 目录级跳过没有枚举子树，只能是「有多少文件未知」，绝不能显示 0。
EXCLUSION_LABELS: dict[str, tuple[str, str]] = {
    EXCLUSION_SYSTEM_DIR: ("系统目录", "dir"),
    EXCLUSION_DIR_NAME: ("目录黑名单", "dir"),
    EXCLUSION_GLOB: ("自定义规则", "dir"),
    EXCLUSION_IGNORE_DIR: ("忽略目录", "dir"),
    EXCLUSION_HIDDEN_SYSTEM: ("隐藏+系统属性", "file"),
    EXCLUSION_EXTENSION: ("扩展名黑名单", "file"),
    EXCLUSION_ROOT_FILE: ("系统根文件", "file"),
    EXCLUSION_REPARSE: ("符号链接/重解析点", "file"),
    EXCLUSION_TOO_SMALL: ("小于最小大小", "file"),
    EXCLUSION_MAX_DEPTH: ("超过递归深度", "dir"),
    EXCLUSION_PROTECTED_SKIP: ("默认不扫描的临时目录", "dir"),
}


@dataclass(frozen=True, slots=True)
class Exclusion:
    """一次规则命中的结果：稳定分类码 + 给 CLI 的说明文本。"""

    code: str
    message: str


def exclusion_kind(code: str) -> str:
    """分类码的作用对象：``dir`` 的文件数不可知，``file`` 的可知。"""
    return EXCLUSION_LABELS.get(code, (code, "file"))[1]


def _is_under_root(root: str, roots: tuple[str, ...]) -> bool:
    """扫描根是否位于任一跳过目录内（含相等）。

    用户明确把扫描根选在 Temp 下的某个文件夹时，跳过规则必须整体失效 ——
    否则他选了个目录、报告却是 0 个文件。

    用 ``safety.canonical`` 而不是纯字符串键：扫描根可能通过 junction/8.3
    短名指向 Temp，字符串前缀看不出来，会让例外失效、整棵树被跳过。
    """
    if not roots:
        return False
    try:
        key = canonical(root)
    except (OSError, ValueError):
        key = _norm(root)
    for candidate in roots:
        try:
            candidate_key = canonical(candidate)
        except (OSError, ValueError):
            candidate_key = _norm(candidate)
        if key == candidate_key or key.startswith(candidate_key.rstrip("\\") + "\\"):
            return True
    return False


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


class Excluder:
    """一次扫描对应一个实例；所有比较均大小写不敏感。"""

    __slots__ = (
        "_enabled",
        "_drive_root",
        "_system_dirs",
        "_any_level_dirs",
        "_extensions",
        "_root_files",
        "_globs",
        "_ignore",
        "_protection",
    )

    def __init__(
        self,
        config: Config,
        root: str,
        extra_globs: list[str] | tuple[str, ...] = (),
        enabled: bool = True,
        ignore_dirs: list[str] | tuple[str, ...] = (),
        protection: ProtectionPolicy | None = None,
    ) -> None:
        self._enabled = enabled
        drive, _ = ntpath.splitdrive(ntpath.abspath(root))
        self._drive_root = drive + "\\" if drive else ""
        self._system_dirs = {_norm(ntpath.join(self._drive_root, name)) for name in config.system_dirs}
        self._any_level_dirs = {name.lower() for name in config.any_level_dirs}
        self._extensions = {ext.lower() for ext in config.exclude_extensions}
        self._root_files = {name.lower() for name in config.root_files}
        self._globs = [pattern for pattern in (*config.globs, *extra_globs) if pattern]
        self._ignore = (
            IgnoreList(Path("dupfind-ignore.json"), list(ignore_dirs)) if ignore_dirs else None
        )
        # M6：Temp 等「默认不扫描」目录。它属于排除规则，所以 --no-exclude
        # 能把它一起关掉（用户明确要求强制扫描时不该再拦）。
        #
        # 例外：只让**覆盖扫描根的那条**跳过规则失效（用户明确选了 Temp 下
        # 某个文件夹）。不能把整份 scanSkip 关掉 —— 用户同时配了
        # ``protect.scanSkip = ["D:\BigCache"]`` 时，D:\BigCache 仍应被跳过。
        self._protection = None
        if enabled and protection is not None:
            root_path = ntpath.abspath(root)
            if _is_under_root(root_path, protection.scan_skip):
                remaining = tuple(
                    item for item in protection.scan_skip if not _is_under_root(root_path, (item,))
                )
                if remaining:
                    from dataclasses import replace

                    self._protection = replace(protection, scan_skip=remaining)
            else:
                self._protection = protection

    def _matches_glob(self, path: str, name: str) -> str | None:
        normalized_path = _norm(path)
        normalized_name = _norm(name)
        for pattern in self._globs:
            normalized_pattern = _norm(pattern)
            if fnmatch.fnmatchcase(normalized_path, normalized_pattern) or fnmatch.fnmatchcase(
                normalized_name, normalized_pattern
            ):
                return pattern
        return None

    def dir_exclusion(self, path: str, name: str) -> Exclusion | None:
        if not self._enabled:
            return None
        if _norm(path) in self._system_dirs:
            return Exclusion(EXCLUSION_SYSTEM_DIR, f"系统目录黑名单({name})")
        if name.lower() in self._any_level_dirs:
            return Exclusion(EXCLUSION_DIR_NAME, f"目录黑名单({name})")
        pattern = self._matches_glob(path, name)
        if pattern is not None:
            return Exclusion(EXCLUSION_GLOB, f"自定义规则({pattern})")
        if self._ignore is not None and self._ignore.contains(path):
            return Exclusion(EXCLUSION_IGNORE_DIR, f"忽略目录({name})")
        if self._protection is not None:
            skip = self._protection.scan_skip_reason(path)
            if skip is not None:
                return Exclusion(EXCLUSION_PROTECTED_SKIP, skip)
        return None

    def file_exclusion(self, path: str, name: str, attributes: int, depth: int) -> Exclusion | None:
        if not self._enabled:
            return None
        if attributes & FILE_ATTRIBUTE_HIDDEN and attributes & FILE_ATTRIBUTE_SYSTEM:
            return Exclusion(EXCLUSION_HIDDEN_SYSTEM, "隐藏+系统属性")
        extension = ntpath.splitext(name)[1].lower()
        if extension and extension in self._extensions:
            return Exclusion(EXCLUSION_EXTENSION, f"扩展名黑名单({extension})")
        if depth == 0 and name.lower() in self._root_files:
            return Exclusion(EXCLUSION_ROOT_FILE, "系统根文件")
        pattern = self._matches_glob(path, name)
        if pattern is not None:
            return Exclusion(EXCLUSION_GLOB, f"自定义规则({pattern})")
        # 忽略清单是子树语义：忽略扫描根治下时，根目录下的直接文件也必须
        # 跳过（子目录由 dir_exclusion 拦截，根下文件只能在这里拦）
        if self._ignore is not None and self._ignore.contains(path):
            return Exclusion(EXCLUSION_IGNORE_DIR, f"忽略目录({ntpath.dirname(path)})")
        return None

    def dir_reason(self, path: str, name: str) -> str | None:
        found = self.dir_exclusion(path, name)
        return None if found is None else found.message

    def file_reason(self, path: str, name: str, attributes: int, depth: int) -> str | None:
        found = self.file_exclusion(path, name, attributes, depth)
        return None if found is None else found.message
