"""配置：内置默认值 + 可选 dupfind.toml 覆盖。"""

from __future__ import annotations

import os
import ntpath
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .units import parse_size

CONFIG_FILENAME = "dupfind.toml"

SYSTEM_ROOT_DIRS: tuple[str, ...] = (
    "Windows",
    "Program Files",
    "Program Files (x86)",
    "ProgramData",
    "$Recycle.Bin",
    "System Volume Information",
    "Recovery",
    "PerfLogs",
)

ANY_LEVEL_DIRS: tuple[str, ...] = (
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".idea",
    ".gradle",
    ".m2",
    "Docker",
    "DockerDesktopWSL",
    # dupfind 自己的隔离区绝不能参与扫描：否则「活副本」和「隔离区里的副本」
    # 会被当成一组，--keep 可能选中隔离区那份，随后 empty 把两份一起删掉。
    "_dupfind_trash",
    # Web 扫描产出的报告目录同理：报告 JSON 是工具自己的产物，不该被当成
    # 待去重的用户数据（两份报告内容一致时还会被报成一组重复文件）。
    "dupfind-reports",
)

EXCLUDE_EXTENSIONS: tuple[str, ...] = (
    ".dll",
    ".exe",
    ".sys",
    ".msi",
    ".cab",
    ".mui",
    ".pdb",
    ".tmp",
    ".log",
    ".etl",
    ".dmp",
)

SYSTEM_ROOT_FILES: tuple[str, ...] = (
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
    "DumpStack.log.tmp",
)

COPY_MARKERS: tuple[str, ...] = (
    "副本",
    "副本(2)",
    "复制",
    "(1)",
    "（1）",
    " - 副本",
    "copy",
    "- copy",
    "copy(2)",
    "(2)",
    "_1",
)


class ConfigError(RuntimeError):
    pass


@dataclass(slots=True)
class Config:
    system_dirs: list[str] = field(default_factory=lambda: list(SYSTEM_ROOT_DIRS))
    any_level_dirs: list[str] = field(default_factory=lambda: list(ANY_LEVEL_DIRS))
    exclude_extensions: list[str] = field(default_factory=lambda: list(EXCLUDE_EXTENSIONS))
    root_files: list[str] = field(default_factory=lambda: list(SYSTEM_ROOT_FILES))
    globs: list[str] = field(default_factory=list)
    copy_markers: list[str] = field(default_factory=lambda: list(COPY_MARKERS))
    min_size: int = 1024
    sample_size: int = 4096
    threads: int = 0  # 0 = 自动（默认 4）
    page_size: int = 10
    keep_mode: str = "ask"
    # --- M6 程序数据保护 ---
    #: 软保护目录（追加到内置 %LOCALAPPDATA%/%APPDATA%），默认不移动
    protect_soft: list[str] = field(default_factory=list)
    #: 扫描跳过目录（追加到内置 Temp），扫描阶段直接不进
    protect_scan_skip: list[str] = field(default_factory=list)
    #: 软保护豁免（只对配置文件生效；Web 不提供入口）
    protect_exempt: list[str] = field(default_factory=list)
    protect_enabled: bool = True
    protect_builtin_version: int | None = None
    # --- 基准目录（reference）---
    #: 基准目录：其中的文件视为应保留的「原件」。与基准重复、位于别处的副本
    #: 在结果页标为可处置；处置时基准目录里的那一份一定保留。**不是保护**：
    #: 它只决定「保留谁」，不阻止清理别处的副本，也不影响扫描。
    reference_dirs: list[str] = field(default_factory=list)
    source: Path | None = None


def default_config() -> Config:
    return Config()


def _as_str_list(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or all(isinstance(item, str) for item in value):
        return [str(item) for item in value] if isinstance(value, list) else []
    raise ConfigError(f"配置项 {key} 必须是字符串数组")


def _as_size(value: Any, key: str) -> int:
    """配置里的大小写成 ``-5`` / ``"abc"`` 时要给出配置错误，而不是崩栈。"""
    try:
        return parse_size(str(value))
    except ValueError as exc:
        raise ConfigError(f"配置项 {key}: {exc}") from exc


def _as_int(value: Any, key: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置项 {key} 必须是整数: {value!r}") from exc


#: Windows 保留设备名：策略摘要层（contracts）会拒绝它们，配置层必须先拦，
#: 否则「扫描跑完写报告时」才抛 ContractError，CLI 变成 traceback。
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


def _require_absolute_dir(value: str, key: str) -> str:
    """保护目录必须是本地绝对路径。

    相对路径会按进程 CWD 解析，同一份配置在不同启动目录下保护不同的东西，
    等于没有保护。盘符根也不接受：``protect.soft = ["D:\\\\"]`` 会让整盘
    都变成不可移动，用户多半是写错了。

    这里的规则必须与 ``contracts.ProtectionVersion.create`` 一致（保留设备名、
    冒号、尾随空格/点）：不一致会让错误推迟到扫描结束写报告时才炸。
    """
    text = str(value or "").strip()
    if not text:
        raise ConfigError(f"配置项 {key} 含空路径")
    normalized = text.replace("/", "\\")
    if normalized.startswith("\\\\?\\"):
        raise ConfigError(f"配置项 {key} 不支持扩展前缀: {value}")
    if not ntpath.isabs(normalized):
        raise ConfigError(f"配置项 {key} 必须是本地绝对路径: {value}")
    drive, rest = ntpath.splitdrive(normalized)
    if not drive or not drive.endswith(":"):
        raise ConfigError(f"配置项 {key} 必须是本地盘符路径: {value}")
    if not rest.strip("\\"):
        raise ConfigError(f"配置项 {key} 不能是盘符根目录: {value}")
    # 先折叠 ``.``/``..`` 再逐段校验：``..`` 本身以点结尾，不折叠会被
    # 「尾随点」规则误杀；折叠后仍有尾随点/冒号/保留名的段才是真非法。
    folded = ntpath.normpath(normalized)
    _, folded_rest = ntpath.splitdrive(folded)
    for part in folded_rest.strip("\\").split("\\"):
        if not part:
            continue
        if part != part.rstrip(" ."):
            raise ConfigError(f"配置项 {key} 的路径段含尾随空格或点: {part!r}")
        if ":" in part:
            raise ConfigError(f"配置项 {key} 的路径段含冒号: {part!r}")
        if part.split(".", 1)[0].upper() in _RESERVED_NAMES:
            raise ConfigError(f"配置项 {key} 的路径段是 Windows 保留设备名: {part!r}")
    return folded


def load_config(explicit: Path | None = None) -> Config:
    path = explicit
    if path is None:
        candidate = Path.cwd() / CONFIG_FILENAME
        if candidate.is_file():
            path = candidate
    config = default_config()
    if path is None:
        return config
    if not path.is_file():
        raise ConfigError(f"配置文件不存在: {path}")
    try:
        with path.open("rb") as fp:
            data = tomllib.load(fp)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"读取配置文件失败: {exc}") from exc

    exclude = data.get("exclude", {})
    files = data.get("files", {})
    scan = data.get("scan", {})
    apply_cfg = data.get("apply", {})
    protect = data.get("protect", {})
    reference = data.get("reference", {})
    for section, name in (
        (exclude, "exclude"),
        (files, "files"),
        (scan, "scan"),
        (apply_cfg, "apply"),
        (protect, "protect"),
        (reference, "reference"),
    ):
        if not isinstance(section, dict):
            raise ConfigError(f"[{name}] 必须是表")

    if "systemDirs" in exclude:
        config.system_dirs = _as_str_list(exclude["systemDirs"], "exclude.systemDirs")
    if "anyLevelDirs" in exclude:
        config.any_level_dirs = _as_str_list(exclude["anyLevelDirs"], "exclude.anyLevelDirs")
    if "extensions" in exclude:
        extensions = _as_str_list(exclude["extensions"], "exclude.extensions")
        config.exclude_extensions = [item if item.startswith(".") else f".{item}" for item in extensions]
    if "rootFiles" in exclude:
        config.root_files = _as_str_list(exclude["rootFiles"], "exclude.rootFiles")
    if "globs" in exclude:
        config.globs = _as_str_list(exclude["globs"], "exclude.globs")
    if "copyMarkers" in files:
        config.copy_markers = _as_str_list(files["copyMarkers"], "files.copyMarkers")
    if "minSize" in scan:
        config.min_size = _as_size(scan["minSize"], "scan.minSize")
    if "sampleSize" in scan:
        config.sample_size = _as_size(scan["sampleSize"], "scan.sampleSize")
    if "threads" in scan:
        config.threads = _as_int(scan["threads"], "scan.threads")
    if "page" in apply_cfg:
        config.page_size = _as_int(apply_cfg["page"], "apply.page")
    if "keep" in apply_cfg:
        config.keep_mode = str(apply_cfg["keep"])
    if "soft" in protect:
        config.protect_soft = _as_str_list(protect["soft"], "protect.soft")
    if "scanSkip" in protect:
        config.protect_scan_skip = _as_str_list(protect["scanSkip"], "protect.scanSkip")
    if "exempt" in protect:
        config.protect_exempt = _as_str_list(protect["exempt"], "protect.exempt")
    # 统一规约成绝对路径：下游策略摘要与判定都用这一份，避免同一配置两种写法。
    config.protect_soft = [_require_absolute_dir(path, "protect.soft") for path in config.protect_soft]
    config.protect_scan_skip = [
        _require_absolute_dir(path, "protect.scanSkip") for path in config.protect_scan_skip
    ]
    config.protect_exempt = [
        _require_absolute_dir(path, "protect.exempt") for path in config.protect_exempt
    ]
    if "enabled" in protect:
        raw_enabled = protect["enabled"]
        if not isinstance(raw_enabled, bool):
            raise ConfigError(f"protect.enabled 必须是布尔值: {raw_enabled!r}")
        config.protect_enabled = raw_enabled
    if "builtinVersion" in protect:
        config.protect_builtin_version = _as_int(protect["builtinVersion"], "protect.builtinVersion")
    if "dirs" in reference:
        config.reference_dirs = _as_str_list(reference["dirs"], "reference.dirs")
    # 基准目录与保护目录同一套校验：相对路径会按 CWD 漂移，盘符根等于整盘
    # 都被当成「原件」。规则复用 _require_absolute_dir，错误文案里的键名
    # 指回 reference.dirs，用户能一眼看出是哪一项写错了。
    config.reference_dirs = [
        _require_absolute_dir(path, "reference.dirs") for path in config.reference_dirs
    ]

    if config.sample_size < 1:
        raise ConfigError("scan.sampleSize 必须大于 0")
    if config.threads < 0:
        raise ConfigError("scan.threads 不能为负")
    if config.page_size < 1:
        raise ConfigError("apply.page 必须大于 0")

    config.source = path
    return config


def resolve_config_path(value: str | None) -> Path | None:
    if not value:
        return None
    return Path(os.path.abspath(value))
