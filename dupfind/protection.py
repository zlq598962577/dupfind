"""M6 程序数据保护：硬保护之外，默认不动用户程序目录。

三层保护，强度递减、来源不同：

* **硬保护**（``safety.protected_reason``）：盘符根的系统目录与系统根文件。
  不可关闭、不可豁免。
* **软保护**（本模块 ``soft``）：``%LOCALAPPDATA%``、``%APPDATA%`` 等程序数据
  目录。默认开启；本期 Web 不提供放行入口，配置文件可显式 ``exempt``。
* **扫描跳过**（本模块 ``scan_skip``）：``%LOCALAPPDATA%\\Temp`` 这类只产生
  噪声的目录，连扫描都不进入（用户仍可用 ``--no-exclude`` 强制扫描）。

为什么软保护要「保留它、只移走普通副本」而不是「整组放弃」：微信/浏览器的
配置副本与用户的照片同内容时，用户真正想清掉的是照片副本，而配置文件一旦
被移走，程序下次启动可能直接坏掉。``apply.resolve_group_plan`` 因此把软保护
簇当作 keeper 候选。

判定统一走 ``safety.canonical``（解析 8.3 短名/junction/大小写），与硬保护
同一套路径规约，避免 ``%LOCALAPPDATA%`` 的 junction 写法绕过。
"""

from __future__ import annotations

import ntpath
import os
import re
from dataclasses import dataclass

from .config import Config
from .contracts import BUILTIN_PROTECTION_VERSION, ProtectionVersion
from .safety import CanonicalCache, canonical

#: 保护类别。写进视图与错误信息，前端据此给文案；字符串稳定。
PROTECTION_HARD = "hard"
PROTECTION_SOFT = "soft"
PROTECTION_PROGRAM_DATA = "program_data"

#: 内置软保护相对用户环境变量的位置。用户配置只能**追加**，不能删除内置项
#: —— 否则一个手滑的配置文件就能让 AppData 重新变成可移动。
BUILTIN_SOFT_DIRS: tuple[tuple[str, str], ...] = (
    ("LOCALAPPDATA", ""),
    ("APPDATA", ""),
)
#: 内置扫描跳过：只产生噪声、几乎不可能是用户想要清理的目标。
BUILTIN_SCAN_SKIP: tuple[tuple[str, str], ...] = (
    ("LOCALAPPDATA", "Temp"),
    ("TEMP", ""),
    ("TMP", ""),
)
#: 软保护的**排除子树**：Temp 是临时目录而不是程序数据。它默认不参与扫描
#: （见上）；用户若显式 ``--no-exclude`` 强制扫描，里面的文件应当可清理，
#: 而不是被「保护」到永远动不了。排除 Temp 也避免把测试/构建的临时目录
#: 误判成程序数据。
BUILTIN_SOFT_EXCLUDE: tuple[tuple[str, str], ...] = (
    ("LOCALAPPDATA", "Temp"),
    ("TEMP", ""),
    ("TMP", ""),
)

#: 视为「程序数据」的目录名（任意层级）。用于 filetypes 的 program-data 类别：
#: 即使不在软保护路径里，``ProgramData``/``AppData`` 这类目录里的文件也不该
#: 混进用户文件视图。
PROGRAM_DATA_DIR_NAMES = frozenset({"appdata", "programdata", "program files", "program files (x86)"})


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _env_dirs(env: dict[str, str] | None) -> list[str]:
    source = os.environ if env is None else env
    result: list[str] = []
    for name, suffix in (*BUILTIN_SOFT_DIRS,):
        raw = source.get(name, "")
        if not raw.strip():
            continue
        base = ntpath.normpath(raw)
        result.append(ntpath.join(base, suffix) if suffix else base)
    return result


def _env_scan_skip(env: dict[str, str] | None) -> list[str]:
    source = os.environ if env is None else env
    result: list[str] = []
    for name, suffix in BUILTIN_SCAN_SKIP:
        raw = source.get(name, "")
        if not raw.strip():
            continue
        base = ntpath.normpath(raw)
        result.append(ntpath.join(base, suffix) if suffix else base)
    return result


def _env_soft_exclude(env: dict[str, str] | None) -> list[str]:
    source = os.environ if env is None else env
    result: list[str] = []
    for name, suffix in BUILTIN_SOFT_EXCLUDE:
        raw = source.get(name, "")
        if not raw.strip():
            continue
        base = ntpath.normpath(raw)
        result.append(ntpath.join(base, suffix) if suffix else base)
    return result


def _dedupe(paths: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for path in paths:
        key = _norm(path)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(os.path.abspath(path))
    ordered.sort(key=_norm)
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class ProtectionPolicy:
    """一次运行生效的保护策略（内置 + 用户配置）。

    ``soft``/``scan_skip``/``exempt`` 都是**绝对路径**；比较时统一用
    ``safety.canonical``，因此 junction/8.3 短名不会绕过。``enabled=False``
    只关闭软保护与扫描跳过（硬保护永远生效），供 CLI 显式排障。
    """

    enabled: bool = True
    soft: tuple[str, ...] = ()
    scan_skip: tuple[str, ...] = ()
    exempt: tuple[str, ...] = ()
    builtin_version: int = BUILTIN_PROTECTION_VERSION
    #: 软保护里要挖掉的子树（默认 Temp）；不算「程序数据」，可正常清理。
    soft_exclude: tuple[str, ...] = ()
    #: 基准目录（``[reference] dirs``）：其中的文件是「应保留的原件」。
    #: 与保护不同——它不阻止清理别处的副本，只决定组内保留哪一份。
    #: 不受 ``enabled`` 控制：这是用户显式写下的保留意图，不是自动推断。
    reference: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # 直接构造（测试/内部调用）时 soft_exclude 常被留空；但「Temp 不是
        # 程序数据」是产品语义而非配置，留空会让 %TEMP% 下的文件被判成
        # 程序数据而永远动不了。这里回落到环境里的 Temp。
        if not self.soft_exclude:
            object.__setattr__(self, "soft_exclude", _dedupe(_env_soft_exclude(None)))

    def _effective_soft(self) -> tuple[str, ...]:
        if not self.enabled:
            return ()
        return self.soft

    def _effective_scan_skip(self) -> tuple[str, ...]:
        return self.scan_skip if self.enabled else ()

    def soft_reason(self, path: str, cache: CanonicalCache | None = None) -> str | None:
        """路径是否位于软保护目录；命中返回人类可读原因。

        用规约后的真实路径做子树判断：``%LOCALAPPDATA%`` 常被写成 junction，
        字符串前缀比较会漏掉真实位置。豁免（``exempt``）与 ``soft_exclude``
        （Temp）都是**子树**语义：命中即不再算程序数据。
        """
        if not self.enabled:
            return None
        if _subtree_reason(path, self._effective_exclude(), "临时目录", cache) is not None:
            return None
        return _subtree_reason(path, self._effective_soft(), "程序数据目录", cache)

    def _effective_exclude(self) -> tuple[str, ...]:
        """软保护里要挖掉的子树：内置 Temp + 用户豁免。"""
        if not self.enabled:
            return ()
        return (*self.soft_exclude, *self.exempt)

    def program_data_reason(self, path: str, cache: CanonicalCache | None = None) -> str | None:
        """用于分类：软保护目录或名字像程序数据的目录都算程序数据。

        Temp/豁免子树先排除：它们在路径上含 ``AppData``，但语义上是临时数据，
        标成「程序数据 · 不会移动」会让用户以为清理不了。
        """
        if not self.enabled:
            return None
        if _subtree_reason(path, self._effective_exclude(), "临时目录", cache) is not None:
            return None
        reason = self.soft_reason(path, cache)
        if reason is not None:
            return reason
        return _program_data_name_reason(path)

    def scan_skip_reason(self, path: str, cache: CanonicalCache | None = None) -> str | None:
        return _subtree_reason(path, self._effective_scan_skip(), "默认不扫描目录", cache)

    def reference_reason(self, path: str, cache: CanonicalCache | None = None) -> str | None:
        """路径是否位于基准目录（子目录继承）；命中返回目录名便于展示。

        与软保护的区别：基准目录**不是保护**。它不阻止清理别处的副本，只让
        组内保留这一份。因此不受 ``enabled`` 控制——用户显式写下的保留意图
        不该被「关闭软保护」的排障开关一起关掉。
        """
        return _subtree_reason(path, self.reference, "基准目录", cache)

    def version(self) -> ProtectionVersion:
        """契约里的保护版本：只哈希有效策略，不含时间戳。

        **不含 reference**：基准目录不是保护策略，也不影响「哪些文件不能被
        移动」——它只改变组内保留谁。把它塞进 ``policySha256`` 会让「改基准
        目录」被误判为保护范围变化而 409，语义上也不属于 ProtectionVersion。
        执行一致性由 ``plan_from_token`` 重跑 ``plan_group`` 保证，不依赖摘要。
        """
        return ProtectionVersion.create(
            enabled=self.enabled,
            soft=self._effective_soft(),
            scan_skip=self._effective_scan_skip(),
            exempt=self.exempt,
            builtin_version=self.builtin_version,
        )

    def summary(self) -> dict[str, object]:
        """给保护面板的只读摘要：哪些地方不会动、哪些地方不会检查。"""
        return {
            "enabled": self.enabled,
            "soft": list(self._effective_soft()),
            "scanSkip": list(self._effective_scan_skip()),
            "exempt": list(self.exempt),
            "builtinVersion": self.builtin_version,
            # 基准目录：不是保护，单独列出供界面解释「为什么保留这一份」
            "reference": list(self.reference),
            # 本期不放行：Web 不提供任何开关，这个字段让前端不必猜
            "allowOverride": False,
        }

    @classmethod
    def from_config(cls, config: Config | None = None, *, env: dict[str, str] | None = None) -> ProtectionPolicy:
        """内置默认 + 用户配置追加。用户只能追加，不能删除内置项。"""
        soft = _env_dirs(env)
        scan_skip = _env_scan_skip(env)
        soft_exclude = _env_soft_exclude(env)
        exempt: list[str] = []
        enabled = True
        builtin_version = BUILTIN_PROTECTION_VERSION
        reference: list[str] = []
        if config is not None:
            soft.extend(config.protect_soft)
            scan_skip.extend(config.protect_scan_skip)
            exempt.extend(config.protect_exempt)
            enabled = config.protect_enabled
            if config.protect_builtin_version is not None:
                builtin_version = int(config.protect_builtin_version)
            reference.extend(config.reference_dirs)
        return cls(
            enabled=enabled,
            soft=_dedupe(soft),
            scan_skip=_dedupe(scan_skip),
            exempt=_dedupe(exempt),
            builtin_version=max(1, builtin_version),
            soft_exclude=_dedupe(soft_exclude),
            reference=_dedupe(reference),
        )


def _subtree_reason(
    path: str,
    roots: tuple[str, ...],
    label: str,
    cache: CanonicalCache | None,
) -> str | None:
    if not roots:
        return None
    try:
        key = cache.canonical(path) if cache is not None else canonical(path)
    except (OSError, ValueError):
        return None
    for root in roots:
        try:
            root_key = cache.canonical_directory(root) if cache is not None else canonical(root)
        except (OSError, ValueError):
            continue
        if key == root_key or key.startswith(root_key.rstrip("\\") + "\\"):
            return f"{label}({ntpath.basename(root) or root})"
    return None


#: 进程内默认策略（无用户配置）。用于 CLI/报告的默认分类；Web 用
#: ``ProtectionPolicy.from_config(manager.config)`` 覆盖。
_DEFAULT: ProtectionPolicy | None = None


def default_policy() -> ProtectionPolicy:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = ProtectionPolicy.from_config(None)
    return _DEFAULT


def reset_default_policy() -> None:
    """测试用：环境变量变化后重建默认策略。"""
    global _DEFAULT
    _DEFAULT = None


def _program_data_name_reason(path: str) -> str | None:
    """路径里有 ``AppData``/``ProgramData``/``Program Files`` 这类目录名。

    与软保护的差别：软保护来自环境变量（``%LOCALAPPDATA%``），这条只看名字，
    因此自定义位置的程序数据目录（``D:\\SomeApp\\ProgramData``）也能识别。
    """
    # Windows 路径两种分隔符都合法：只按 ``\`` 分段会让 ``D:/x/AppData/y``
    # 这类写法漏判，而目录级缓存按 normpath 归一后两者共用一个结果 —— 判定
    # 必须与写法无关，否则结果会取决于报告里哪种写法先出现。
    for part in re.split(r"[\\/]", str(path)):
        if part.lower() in PROGRAM_DATA_DIR_NAMES:
            return f"程序数据目录({part})"
    return None


def protected_reason(
    path: str, cache: CanonicalCache | None = None, policy: ProtectionPolicy | None = None
) -> str | None:
    """硬保护 + 软保护 + 程序数据目录的合并判定；前者优先。

    与 ``safety.protected_reason`` 的分工：那个只看系统目录（不可配置），
    这个额外叠加软保护与程序数据。``apply`` 与视图都必须走这里，避免
    「视图标了不可移动、执行却把它移走」这种自相矛盾。

    程序数据（``AppData``/``ProgramData``/``Program Files`` 目录名）与软保护
    同样受 ``enabled`` 控制：``enabled=False`` 是 CLI/配置层的排障开关，
    Web 不提供入口。
    """
    from .safety import protected_reason as hard_reason

    reason = hard_reason(path, cache)
    if reason is not None:
        return reason
    active = policy if policy is not None else default_policy()
    # 走 program_data_reason 而不是裸的名字匹配：它会先排除 Temp/豁免子树，
    # 否则 %LOCALAPPDATA%\Temp 下的文件（测试与临时目录的常态）会被误判成
    # 程序数据而永远动不了。
    return active.program_data_reason(path, cache)


def protection_category(
    path: str,
    policy: ProtectionPolicy | None = None,
    cache: CanonicalCache | None = None,
) -> str | None:
    """视图用的保护类别：hard / soft / program_data / None。

    ``cache`` 必须由批量调用方传入（例如一次 ``build_view`` 一个实例）：
    每次判定都要 ``realpath``，上万文件时无缓存会拖到数秒。
    """
    from .safety import protected_reason as hard_reason

    if hard_reason(path, cache) is not None:
        return PROTECTION_HARD
    active = policy if policy is not None else default_policy()
    if active.soft_reason(path, cache) is not None:
        return PROTECTION_SOFT
    if active.program_data_reason(path, cache) is not None:
        return PROTECTION_PROGRAM_DATA
    return None


__all__ = [
    "BUILTIN_PROTECTION_VERSION",
    "BUILTIN_SCAN_SKIP",
    "BUILTIN_SOFT_DIRS",
    "PROGRAM_DATA_DIR_NAMES",
    "PROTECTION_HARD",
    "PROTECTION_PROGRAM_DATA",
    "PROTECTION_SOFT",
    "ProtectionPolicy",
    "default_policy",
    "protected_reason",
    "protection_category",
    "reset_default_policy",
]
