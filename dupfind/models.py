"""贯穿扫描/校验/报告阶段的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


@dataclass(slots=True, eq=False)
class FileEntry:
    """一个参与筛选的文件（仅保存必要元数据，控制内存占用）。"""

    path: str
    name: str
    size: int
    mtime: float
    attributes: int
    # 延迟填充字段：只有进入候选组后才计算
    allocated: int | None = None
    file_id: tuple[int, int] | None = None
    normalized_name: str = ""
    tokens: frozenset[str] = frozenset()
    shared: bool = False
    unstable: bool = False

    @property
    def identity(self) -> tuple[str, tuple[int, int]] | str:
        """用于识别"同一物理文件"的键；拿不到 FileId 时退回路径。"""
        if self.file_id is None:
            return self.path
        return self.file_id


@dataclass(slots=True)
class ExclusionStat:
    """按排除分类码聚合的命中数。

    目录级跳过不枚举子树，所以 ``dirs > 0`` 时文件数只是「已知部分」；
    报告里必须带 ``filesKnown=false``，前端显示「另有未知数量」而不是 0。
    """

    dirs: int = 0
    files: int = 0


@dataclass(slots=True)
class ScanStats:
    root: str
    started_at: datetime
    files_scanned: int = 0
    excluded_dirs: int = 0
    excluded_files: int = 0
    access_denied: int = 0
    errors: int = 0
    partial: bool = False
    duration_ms: int = 0
    # 仅为摘要展示，不写入报告
    reparse_skipped: int = 0
    #: 当前正在遍历的目录；进度回调读取，不写入报告
    current_dir: str = ""
    #: 排除命中按分类码聚合；键是 ``exclude.EXCLUSION_*``，写入报告 scan.exclusions
    exclusions: dict[str, ExclusionStat] = field(default_factory=dict)
    #: 覆盖账七分区（含 sameSizeFiles）；None 表示这次扫描没有生成覆盖记录。
    #: 写入报告时由 build_report 自检，读取时缺失的旧报告保持 None，绝不补 0。
    coverage: dict[str, int] | None = None


@dataclass(slots=True)
class GroupRecord:
    id: int
    status: str
    size: int
    savings_bytes: int
    files: list[FileEntry] = field(default_factory=list)
    hash_value: str | None = None


@dataclass(slots=True)
class ScanResult:
    files: list[FileEntry]
    stats: ScanStats
