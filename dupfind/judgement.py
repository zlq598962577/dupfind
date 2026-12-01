"""一次视图/批量判定内的保护与隔离区判定缓存（目录级）。

判定结果通常只取决于文件所在目录：

* 保护（硬保护 / 软保护 / 目录名形式的程序数据）都是「目录子树」语义；
* 隔离区判定是规约路径的前缀比较，同样只看父目录；
* 基准目录（reference）也是子树语义，只看父目录。

三条例外必须逐文件判定（回退到原函数）：

1. **文件名本身参与判定**：``safety`` 对盘符根下的 ``pagefile.sys`` 等按
   文件名判定；``protection._program_data_name_reason`` 也会匹配路径的每
   一段（含文件名）——文件恰好叫 ``AppData`` 时逐文件判定受保护。
2. **路径写法特殊**：8.3 短名、尾随空格/点，见
   :meth:`dupfind.safety.CanonicalCache.resolves_file_level`。
3. **目录经 junction 解析后落在盘符根**：探针会落到根下，但根文件规则
   依赖文件名，不能共用目录结果。

``apply._is_in_trash`` 是执行端的同义判定（只处理单个文件）；这里的实现
必须与它逐字一致，``tests/test_view_judgement.py`` 负责守住等价性。
"""

from __future__ import annotations

import ntpath
import os

from .protection import (
    PROGRAM_DATA_DIR_NAMES,
    ProtectionPolicy,
    default_policy,
    protected_reason,
    protection_category,
)
from .safety import CanonicalCache

#: 目录级判定用的合成文件名。故意包含 Windows 文件名非法字符（``<``/``>``），
#: 这样它不可能与真实的隔离区目录或保护根同名并被误命中。
_PROBE_NAME = "<dupfind-judgement-probe>"

#: 文件级 memo 的上限：目录级缓存已承担主要收益，超过上限后只走目录缓存，
#: 避免百万文件级报告为 memo 额外付出上百 MB 内存。
_FILE_MEMO_LIMIT = 200_000


def _dir_key(parent: str) -> str:
    """目录缓存键。

    只折叠大小写，**不做 normpath**：``D:/a``、``D:\\a``、``C:\\x\\..\\a``
    指向同一物理目录，但 program_data 的名字判定按原始分段进行，不同拼写
    的判定可能不同。归并键会让「先被查询的写法」替整个目录定结果；保留
    拼写则每种写法各自与逐文件判定一致。正常扫描产出的拼写统一，不会因此
    重复判定。
    """
    return os.path.normcase(parent)


def _is_drive_root(path: str) -> bool:
    drive, rest = ntpath.splitdrive(path)
    return bool(drive) and not rest.strip("\\")


class PathJudgement:
    """一次构建视图/批量判定内的判定缓存。

    ``cache`` 由调用方共享（一次 ``build_view`` / ``build_plan`` 一个实例），
    目录级缓存与 ``CanonicalCache`` 的父目录缓存叠加，成本接近纯内存。
    """

    __slots__ = ("_policy", "_trash", "_cache", "_dirs", "_files")

    def __init__(
        self,
        policy: ProtectionPolicy | None = None,
        trash: str | None = None,
        cache: CanonicalCache | None = None,
    ) -> None:
        self._policy = policy if policy is not None else default_policy()
        self._trash = trash
        self._cache = cache if cache is not None else CanonicalCache()
        # 目录键 → (保护类别, 原因文本, 是否在隔离区, 基准目录名)
        self._dirs: dict[str, tuple[str | None, str | None, bool, str | None]] = {}
        # 文件路径 → 同样的四元组：同一文件在视图、聚簇与 plan_group 里
        # 会被问 3 次以上，缓存后每次都是 dict 查找
        self._files: dict[str, tuple[str | None, str | None, bool, str | None]] = {}

    @property
    def cache(self) -> CanonicalCache:
        return self._cache

    def protection_category(self, path: str) -> str | None:
        """视图用的保护类别：hard / soft / program_data / None。"""
        return self._judge(path)[0]

    def protected_reason(self, path: str) -> str | None:
        """``plan_group`` 使用的豁免/拒绝原因文本。"""
        return self._judge(path)[1]

    def in_trash(self, path: str) -> bool:
        """文件是否已经躺在隔离区里。"""
        return self._judge(path)[2]

    def reference_reason(self, path: str) -> str | None:
        """文件是否位于基准目录（子目录继承）；命中返回目录名。"""
        return self._judge(path)[3]

    def _judge(self, path: str) -> tuple[str | None, str | None, bool, str | None]:
        hit = self._files.get(path)
        if hit is not None:
            return hit
        parent = ntpath.dirname(path)
        name = ntpath.basename(path)
        if (
            not parent
            or self._cache.resolves_file_level(path)
            or name.lower() in PROGRAM_DATA_DIR_NAMES
        ):
            # 文件名本身可能受保护（根文件 / AppData 这类名字），逐文件判定
            hit = self._compute(path)
        elif _is_drive_root(self._cache.canonical_directory(parent)):
            # 父目录是指向盘符根的 junction：探针会落在根下，但根文件规则
            # 按文件名判定，固定探针名会漏判，逐文件处理
            hit = self._compute(path)
        else:
            key = _dir_key(parent)
            hit = self._dirs.get(key)
            if hit is None:
                hit = self._compute(ntpath.join(parent, _PROBE_NAME))
                self._dirs[key] = hit
        if len(self._files) < _FILE_MEMO_LIMIT:
            self._files[path] = hit
        return hit

    def _compute(self, probe: str) -> tuple[str | None, str | None, bool, str | None]:
        return (
            protection_category(probe, self._policy, self._cache),
            protected_reason(probe, self._cache, self._policy),
            _in_trash(probe, self._trash, self._cache) if self._trash else False,
            self._policy.reference_reason(probe, self._cache),
        )


def _in_trash(path: str, trash: str, cache: CanonicalCache) -> bool:
    """与 ``apply._is_in_trash`` 相同的判定。

    执行端保留自己的实现（``apply`` 是核心层，不能反向依赖本模块的缓存
    语义）；两处必须一致，由等价性测试守住。
    """
    try:
        trash_key = cache.canonical_directory(trash)
        path_key = cache.canonical(path)
        return ntpath.commonpath([path_key, trash_key]) == trash_key
    except ValueError:
        return False
