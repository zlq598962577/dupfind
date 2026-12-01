"""v0.2 共享契约：五类身份对象、统一错误码、coverage 分区与报告时效。

M1/M2/M3/M4 只能依赖本模块的这一份定义。各线另写一套同名对象，会让同一份
报告在不同入口被当成不同身份，最终把用户引到对错误报告执行处置。

约束：只用 stdlib + ``safety.canonical``，禁止 FastAPI/Pydantic，``restore.py``
可以直接依赖本模块。JSON 字段一律 camelCase；任何纳秒时间戳（mtimeNs）都是
十进制字符串 —— JavaScript 的 Number 只有 53 位精度，数字形式会在浏览器里
悄悄丢位，两个不同的文件就可能被认成同一份。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import ntpath
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NoReturn, Self

from .safety import canonical

#: 契约对象自身的版本。任何形状变化（含新增必填字段）都必须递增。
CONTRACT_VERSION = 1
#: 报告有效期。窗口是 [startedAt, startedAt + 86400)，恰好 86400 秒即失效。
REPORT_MAX_AGE_SECONDS = 86400
#: 超过这个大小的报告默认不算 sha256（读整份报告会拖慢加载）。
REPORT_SHA256_MAX_BYTES = 64 * 1024 * 1024
#: 服务端预置计划的有效期（gate 层执行，契约只冻结数值）。
PLAN_TOKEN_TTL_SECONDS = 1800
PROTECTION_SCHEMA_VERSION = 1
BUILTIN_PROTECTION_VERSION = 1
#: Web 还原只允许这两种冲突策略；overwrite 会覆盖用户文件，Web 不提供。
RESTORE_CONFLICT_MODES: tuple[str, ...] = ("skip", "rename")

KIND_REPORT_FINGERPRINT = "report_fingerprint"
KIND_TRASH_FINGERPRINT = "trash_fingerprint"
KIND_PLAN_TOKEN = "plan_token"
KIND_RESTORE_TOKEN = "restore_token"

#: 报告时效三态。后两者同时用作 capabilities.reason，清理入口必须关闭。
FRESHNESS_FRESH = "fresh"
FRESHNESS_EXPIRED = "expired"
FRESHNESS_AGE_UNKNOWN = "age_unknown"

#: coverage 是文件级互斥分区，七项之和必须等于 sameSizeFiles。
COVERAGE_PARTITIONS: tuple[str, ...] = (
    "nameFilteredOut",
    "sampleOnly",
    "contentCompared",
    "contentCompareFailed",
    "shared",
    "hashSkipped",
    "unprocessed",
)
COVERAGE_TOTAL_KEY = "sameSizeFiles"

#: 令牌的防滥用上限。业务上限（一次 100 组）由 gate 层独立执行。
MAX_TOKEN_GROUPS = 1000
MAX_TOKEN_PATHS = 50000

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
#: 非纳秒整数（计数/大小/组号）留在 JS 安全整数范围内；mtimeNs 走字符串 int64。
_INT_MAX = (1 << 53) - 1
_MAX_PATH = 32767
_MAX_ISO = 64
#: 报告里的 startedAt 是外部数据：空串/超长非法值仍要能生成指纹供查看，
#: 只是 report_freshness 返回 age_unknown；这里只挡无上限的垃圾字符串。
_MAX_STARTED_AT = 1024
_MAX_POLICY = 64
_MAX_REASON = 500
_MAX_IDENTITY = 512

_DRIVE_RE = re.compile(r"^[A-Za-z]:$")
_POLICY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_NS_RE = re.compile(r"^(0|-?[1-9][0-9]*)$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_INVALID_NAME_CHARS = frozenset('<>:"|?*')
#: Windows 保留设备名不能作为普通文件名；带扩展名也算（CON.txt 同样打不开）。
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
_MAX_SEGMENT = 255


class ErrorCode(StrEnum):
    """错误码字符串是对外合同的一部分，已发布的值永远不得修改。"""

    REPORT_CHANGED = "report_changed"
    REPORT_CHANGING = "report_changing"
    REPORT_PARTIAL = "report_partial"
    REPORT_EXPIRED = "report_expired"
    PLAN_CHANGED = "plan_changed"
    RESTORE_CHANGED = "restore_changed"
    TRASH_CHANGED = "trash_changed"
    TRASH_BUSY = "trash_busy"
    TRASH_INVALID = "trash_invalid"
    PREVIEW_REQUIRED = "preview_required"
    REPORT_INVALID = "report_invalid"
    REPORT_MISSING = "report_missing"
    BATCH_LIMIT_EXCEEDED = "batch_limit_exceeded"
    ITEMS_REQUIRED = "items_required"
    GROUP_IDS_REQUIRED = "group_ids_required"
    INVALID_KEEPER = "invalid_keeper"
    CONFIG_INVALID = "config_invalid"
    #: 手动状态标记的目标值非法（只允许 ignored / pending）。v0.2 追加，
    #: 既有 17 个码与 HTTP 映射不变（§12.4 允许追加）。
    STATE_INVALID = "state_invalid"


ERROR_HTTP_STATUS: Mapping[ErrorCode, int] = MappingProxyType(
    {
        ErrorCode.REPORT_CHANGED: 409,
        ErrorCode.REPORT_CHANGING: 409,
        ErrorCode.REPORT_PARTIAL: 409,
        ErrorCode.REPORT_EXPIRED: 409,
        ErrorCode.PLAN_CHANGED: 409,
        ErrorCode.RESTORE_CHANGED: 409,
        ErrorCode.TRASH_CHANGED: 409,
        ErrorCode.TRASH_BUSY: 409,
        ErrorCode.TRASH_INVALID: 422,
        ErrorCode.PREVIEW_REQUIRED: 409,
        ErrorCode.REPORT_INVALID: 422,
        ErrorCode.REPORT_MISSING: 404,
        ErrorCode.BATCH_LIMIT_EXCEEDED: 422,
        ErrorCode.ITEMS_REQUIRED: 400,
        ErrorCode.GROUP_IDS_REQUIRED: 400,
        ErrorCode.INVALID_KEEPER: 422,
        ErrorCode.CONFIG_INVALID: 422,
        ErrorCode.STATE_INVALID: 422,
    }
)
ERROR_CODES: frozenset[str] = frozenset(code.value for code in ErrorCode)


class ContractError(ValueError):
    """契约解析/校验失败。``code`` 决定 HTTP 状态与前端动作。"""

    def __init__(self, code: ErrorCode, message: str, current: Any = None) -> None:
        self.code = ErrorCode(code)
        self.message = str(message)
        self.current = current
        super().__init__(self.message)

    @property
    def http_status(self) -> int:
        return ERROR_HTTP_STATUS[self.code]

    @property
    def detail(self) -> dict[str, Any]:
        return {"code": self.code.value, "message": self.message, "current": self.current}

    @property
    def body(self) -> dict[str, Any]:
        return {"detail": self.detail}


def error_body(code: ErrorCode | str, message: str = "", current: Any = None) -> dict[str, Any]:
    """统一错误体：``{detail:{code,message,current}}``。"""
    return {"detail": {"code": str(ErrorCode(code)), "message": str(message), "current": current}}


def _fail(code: ErrorCode, message: str, current: Any = None) -> NoReturn:
    raise ContractError(code, message, current)


def _require_str(
    value: object,
    label: str,
    code: ErrorCode,
    *,
    min_len: int = 1,
    max_len: int,
) -> str:
    if not isinstance(value, str):
        _fail(code, f"{label} 必须是字符串: {value!r}")
    if not min_len <= len(value) <= max_len:
        _fail(code, f"{label} 长度必须在 {min_len}..{max_len} 之间")
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        _fail(code, f"{label} 含 C0/C1/DEL 控制字符")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(code, f"{label} 含非法 Unicode 代理字符")
    return value


def _require_raw_string(
    value: object,
    label: str,
    code: ErrorCode,
    *,
    min_len: int = 0,
    max_len: int,
) -> str:
    """报告里的原始值（如 startedAt）：只需可编码，不因内容非法而拒绝查看。"""
    if not isinstance(value, str):
        _fail(code, f"{label} 必须是字符串: {value!r}")
    if not min_len <= len(value) <= max_len:
        _fail(code, f"{label} 长度必须在 {min_len}..{max_len} 之间")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(code, f"{label} 含非法 Unicode 代理字符")
    return value


def _require_int(
    value: object,
    label: str,
    code: ErrorCode,
    *,
    minimum: int = 0,
    maximum: int = _INT_MAX,
) -> int:
    # bool 是 int 的子类：True 冒充 1 会让「布尔配置」悄悄变成有效数字。
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(code, f"{label} 必须是整数: {value!r}")
    if not minimum <= value <= maximum:
        _fail(code, f"{label} 超出允许范围: {value!r}")
    return value


def _require_bool(value: object, label: str, code: ErrorCode) -> bool:
    if not isinstance(value, bool):
        _fail(code, f"{label} 必须是布尔值: {value!r}")
    return value


def _require_mapping(value: object, label: str, code: ErrorCode) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(code, f"{label} 必须是对象: {value!r}")
    for key in value:
        if not isinstance(key, str):
            _fail(code, f"{label} 的字段名必须是字符串")
    return value


def _require_list(value: object, label: str, code: ErrorCode) -> list[Any]:
    if not isinstance(value, list):
        _fail(code, f"{label} 必须是数组")
    return value


def _require_sequence(value: object, label: str, code: ErrorCode) -> tuple[Any, ...]:
    """公开工厂只接受 list/tuple；dict/str/None 会静默取键或抛 TypeError，必须拒绝。"""
    if not isinstance(value, (list, tuple)):
        _fail(code, f"{label} 必须是数组（list/tuple）")
    return tuple(value)


def _check_fields(
    raw: Mapping[str, Any],
    label: str,
    code: ErrorCode,
    *,
    required: set[str],
    optional: set[str] | None = None,
    tolerate_unknown: bool,
) -> None:
    optional = optional or set()
    missing = required - raw.keys()
    if missing:
        _fail(code, f"{label} 缺少字段: {', '.join(sorted(missing))}")
    if not tolerate_unknown:
        extra = raw.keys() - required - optional
        if extra:
            _fail(code, f"{label} 含未知字段: {', '.join(sorted(extra))}")


def _check_component(part: str, label: str, code: ErrorCode) -> None:
    if len(part) > _MAX_SEGMENT:
        _fail(code, f"{label} 的路径段超过 {_MAX_SEGMENT} 字符")
    if part in (".", ".."):
        _fail(code, f"{label} 含 '.' 或 '..' 路径段")
    if part != part.rstrip(" ."):
        # Windows 会静默剥掉尾随空格/点，两个字符串可能指向同一个文件。
        _fail(code, f"{label} 的路径段含尾随空格或点: {part!r}")
    if ":" in part:
        _fail(code, f"{label} 的路径段含冒号（备用数据流）: {part!r}")
    if any(char in _INVALID_NAME_CHARS for char in part):
        _fail(code, f"{label} 的路径段含非法字符: {part!r}")
    if part.split(".", 1)[0].upper() in _RESERVED_NAMES:
        _fail(code, f"{label} 的路径段是 Windows 保留设备名: {part!r}")


def _validate_abs_path(value: object, label: str, code: ErrorCode) -> str:
    text = _require_str(value, label, code, max_len=_MAX_PATH)
    if text.startswith(("\\\\?\\", "\\\\.\\")):
        _fail(code, f"{label} 不能带扩展长度/设备前缀: {text}")
    if text.startswith("\\\\"):
        _fail(code, f"{label} 必须是本地盘符路径（不接受 UNC）: {text}")
    if "/" in text:
        _fail(code, f"{label} 必须使用反斜杠: {text}")
    drive, rest = ntpath.splitdrive(text)
    if _DRIVE_RE.fullmatch(drive) is None or not rest.startswith("\\"):
        _fail(code, f"{label} 不是绝对的本地盘符路径: {text}")
    if not ntpath.isabs(text):
        _fail(code, f"{label} 不是绝对路径: {text}")
    parts = rest[1:].split("\\")
    if not parts or any(part == "" for part in parts):
        _fail(code, f"{label} 含空路径段: {text}")
    for part in parts:
        _check_component(part, label, code)
    return text


def _validate_relpath(value: object, label: str, code: ErrorCode) -> str:
    text = _require_str(value, label, code, max_len=_MAX_PATH)
    if text.startswith(("\\", "/")):
        _fail(code, f"{label} 必须是相对路径: {text}")
    if "/" in text:
        _fail(code, f"{label} 必须使用反斜杠: {text}")
    drive, _ = ntpath.splitdrive(text)
    if drive:
        _fail(code, f"{label} 不能带盘符: {text}")
    parts = text.split("\\")
    if any(part == "" for part in parts):
        _fail(code, f"{label} 含空路径段: {text}")
    for part in parts:
        _check_component(part, label, code)
    return text


def _require_policy(value: object, code: ErrorCode) -> str:
    policy = _require_str(value, "policy", code, max_len=_MAX_POLICY)
    if _POLICY_RE.fullmatch(policy) is None:
        _fail(code, f"policy 必须是小写标识符: {policy!r}")
    return policy


def _require_conflict_mode(value: object, code: ErrorCode) -> str:
    mode = _require_str(value, "onConflict", code, max_len=16)
    if mode not in RESTORE_CONFLICT_MODES:
        _fail(code, f"onConflict 必须是 {RESTORE_CONFLICT_MODES} 之一: {mode!r}")
    return mode


def _require_digest(value: object, label: str, code: ErrorCode) -> str:
    text = _require_str(value, label, code, max_len=64)
    if _DIGEST_RE.fullmatch(text) is None:
        _fail(code, f"{label} 必须是 64 位小写十六进制 SHA-256")
    return text


def _require_ns(value: object, label: str, code: ErrorCode) -> int:
    try:
        return ns_from_json(value, field=label)
    except ValueError as exc:
        raise ContractError(code, str(exc)) from exc


def _parse_aware_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > _MAX_ISO:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # 没有时区的时刻无法判断「24 小时前」，只能 fail-closed。
        return None
    return parsed


def _require_aware_iso(value: object, label: str, code: ErrorCode) -> str:
    text = _require_str(value, label, code, max_len=_MAX_ISO)
    if _parse_aware_iso(text) is None:
        _fail(code, f"{label} 必须是带时区的 ISO 8601 时间: {text}")
    return text


def _normalize_timestamp(value: datetime | str, label: str, code: ErrorCode) -> str:
    # 统一折算到 UTC 秒级：datetime 与它的 isoformat 字符串、+08:00 与 Z
    # 必须得到同一个摘要，否则同一时刻会被判成 plan_changed/restore_changed。
    if isinstance(value, datetime):
        if value.tzinfo is None:
            _fail(code, f"{label} 必须带时区")
        parsed: datetime = value
    else:
        text = _require_str(value, label, code, max_len=_MAX_ISO)
        aware = _parse_aware_iso(text)
        if aware is None:
            _fail(code, f"{label} 必须是带时区的 ISO 8601 时间: {text}")
        parsed = aware
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def ns_to_json(value: int) -> str:
    """纳秒整数 -> JSON 十进制字符串。"""
    _require_int(value, "mtimeNs", ErrorCode.REPORT_INVALID, minimum=_INT64_MIN, maximum=_INT64_MAX)
    return str(value)


def ns_from_json(value: object, *, field: str = "mtimeNs") -> int:
    """JSON 十进制字符串 -> 纳秒整数；拒绝 JSON 数字与浮点写法。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是十进制字符串，不能是 JSON 数字")
    # 先限长再跑正则：避免超长字符串在正则/整数转换上做无谓工作。
    if len(value) > 20:
        raise ValueError(f"{field} 超出 64 位范围: {value!r}")
    if not _NS_RE.fullmatch(value):
        raise ValueError(f"{field} 不是规范的十进制字符串: {value!r}")
    number = int(value)
    if not _INT64_MIN <= number <= _INT64_MAX:
        raise ValueError(f"{field} 超出 64 位范围: {value!r}")
    return number


def canonical_json(value: Any) -> str:
    """摘要输入的唯一序列化：键排序、紧凑分隔、拒绝 NaN/Infinity 与浮点。

    JSON 会把 ``{1: "x"}`` 与 ``{"1": "x"}`` 序列化成同一个字符串，等于让
    非字符串键可以替换掉同名键而不改变摘要；所以这里只接受字符串键。
    """
    _require_json_tree(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _require_json_tree(value: Any) -> None:
    """摘要树只允许 JSON 原生类型；float 会带来 -0.0/精度/跨版本表示差异。"""
    stack = [value]
    # 自引用容器会让 json.dumps 抛 ValueError，但这里的遍历会先死循环；
    # 记录容器 id 并在重复出现时直接失败。
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            marker = id(item)
            if marker in seen:
                raise ValueError("摘要输入含循环引用")
            seen.add(marker)
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError(f"摘要输入的键必须是字符串: {key!r}")
                stack.append(child)
        elif isinstance(item, (list, tuple)):
            # tuple 与 list 序列化成同一个 JSON 数组，是同一个值，不存在摘要歧义。
            marker = id(item)
            if marker in seen:
                raise ValueError("摘要输入含循环引用")
            seen.add(marker)
            stack.extend(item)
        elif item is None or isinstance(item, (str, bool, int)):
            continue
        elif isinstance(item, float):
            raise ValueError(f"摘要输入不允许浮点数: {item!r}")
        else:
            raise ValueError(f"摘要输入含不支持的类型: {type(item).__name__}")


def _digest_or_fail(value: Any, code: ErrorCode) -> str:
    """create 工厂的摘要入口：摘要前置校验的失败也要变成 ContractError。"""
    try:
        return digest_json(value)
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise ContractError(code, f"摘要输入非法: {exc}") from exc


def sha256_digest(data: str | bytes | bytearray | memoryview) -> str:
    if isinstance(data, str):
        payload = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray, memoryview)):
        payload = bytes(data)
    else:
        # bytes(5) 会静默变成 5 个 NUL；把大小/布尔误当内容会让 marker 摘要失去意义。
        raise TypeError("sha256_digest 只接受 str/bytes/bytearray/memoryview")
    return hashlib.sha256(payload).hexdigest()


def digest_json(value: Any) -> str:
    return sha256_digest(canonical_json(value))


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def report_path_key(path: str) -> str:
    """报告身份：同一文件的不同写法（大小写/相对段）必须得到同一个键。

    先做语法校验：``os.path.abspath`` 会把 UNC/盘符相对路径静默拼成看似合法的
    键（``C:foo`` -> ``<cwd>\\foo``），两个不同来源就可能被认成同一份报告。
    """
    return _path_key(_validate_abs_path(path, "path", ErrorCode.REPORT_INVALID))


_MISSING = object()


def _mapping_get(counts: Mapping[str, object], key: str) -> object:
    """用 .get 而不是 in + []：__contains__ 与 __getitem__ 不一致的 Mapping 会抛 KeyError。"""
    try:
        return counts.get(key, _MISSING)
    except (KeyError, TypeError) as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"coverage 无法读取字段 {key}") from exc


def coverage_total(counts: Mapping[str, object]) -> int:
    if not isinstance(counts, Mapping):
        raise ContractError(ErrorCode.REPORT_INVALID, "coverage 必须是对象")
    total = 0
    for name in COVERAGE_PARTITIONS:
        value = _mapping_get(counts, name)
        if value is _MISSING:
            raise ContractError(ErrorCode.REPORT_INVALID, f"coverage 缺少分区: {name}")
        total += _require_int(value, f"coverage.{name}", ErrorCode.REPORT_INVALID)
    return total


def validate_coverage(
    counts: Mapping[str, object],
    *,
    same_size_files: int | None = None,
) -> int:
    """校验七个互斥分区；未知字段按可选元数据容忍。返回分区合计。

    sameSizeFiles 必须来自 coverage 对象本身或显式参数；两边都没有时拒绝，
    不能静默只校验七项，否则 M1 少写一个分区也发现不了。
    """
    total = coverage_total(counts)
    embedded_value = _mapping_get(counts, COVERAGE_TOTAL_KEY)
    embedded: int | None = None
    if embedded_value is not _MISSING:
        embedded = _require_int(
            embedded_value,
            COVERAGE_TOTAL_KEY,
            ErrorCode.REPORT_INVALID,
        )
    if same_size_files is not None:
        expected: int | None = _require_int(
            same_size_files,
            COVERAGE_TOTAL_KEY,
            ErrorCode.REPORT_INVALID,
        )
        if embedded is not None and embedded != expected:
            raise ContractError(
                ErrorCode.REPORT_INVALID,
                f"coverage 对象的 {COVERAGE_TOTAL_KEY} {embedded} 与显式参数 {expected} 不一致",
                current={"coverage": embedded, "argument": expected},
            )
    else:
        expected = embedded
    if expected is None:
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            f"coverage 缺少 {COVERAGE_TOTAL_KEY}；必须从 coverage 对象读取或显式传入",
        )
    if total != expected:
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            f"coverage 七分区合计 {total} 与 {COVERAGE_TOTAL_KEY} {expected} 不一致",
            current={"coverageTotal": total, COVERAGE_TOTAL_KEY: expected},
        )
    return total


def _age_seconds(started_at: object, now: datetime | None) -> float | None:
    # now 的时区是调用方编程错误，不论 started_at 是否合法都要立刻暴露；
    # 否则错的时区会被 age_unknown 静默掩盖。
    if now is not None and not isinstance(now, datetime):
        raise TypeError("now 必须是带时区的 datetime")
    if now is not None and now.tzinfo is None:
        raise ValueError("now 必须带时区")
    started = _parse_aware_iso(started_at)
    if started is None:
        return None
    moment = now if now is not None else datetime.now().astimezone()
    age = (moment - started).total_seconds()
    if age < 0:
        return None
    return age


def report_age_seconds(started_at: object, *, now: datetime | None = None) -> int | None:
    """报告年龄（秒，截断到整数秒）；缺失/非法/未来/无时区一律 None。"""
    age = _age_seconds(started_at, now)
    return None if age is None else int(age)


def report_freshness(started_at: object, *, now: datetime | None = None) -> str:
    """返回 fresh / expired / age_unknown；后两者都必须关闭清理入口。"""
    age = _age_seconds(started_at, now)
    if age is None:
        return FRESHNESS_AGE_UNKNOWN
    if age >= REPORT_MAX_AGE_SECONDS:
        return FRESHNESS_EXPIRED
    return FRESHNESS_FRESH


@dataclass(frozen=True, slots=True)
class ReportFingerprint:
    path: str
    size: int
    mtime_ns: int
    scan_started_at: str | None
    sha256: str | None = None
    kind: str = KIND_REPORT_FINGERPRINT

    def __post_init__(self) -> None:
        code = ErrorCode.REPORT_INVALID
        if self.kind != KIND_REPORT_FINGERPRINT:
            _fail(code, f"报告指纹 kind 非法: {self.kind!r}")
        _validate_abs_path(self.path, "report.path", code)
        _require_int(self.size, "report.size", code)
        _require_int(self.mtime_ns, "report.mtimeNs", code, minimum=_INT64_MIN, maximum=_INT64_MAX)
        if self.scan_started_at is not None:
            # 故意不要求可解析：缺失/空串/非法时间戳仍要能加载报告查看，
            # 只是 report_freshness 会返回 age_unknown 并关闭清理入口。
            _require_raw_string(
                self.scan_started_at,
                "report.scanStartedAt",
                code,
                max_len=_MAX_STARTED_AT,
            )
        if self.sha256 is not None:
            _require_digest(self.sha256, "report.sha256", code)

    @property
    def path_key(self) -> str:
        return report_path_key(self.path)

    def same_as(self, other: object) -> bool:
        if not isinstance(other, ReportFingerprint):
            return False
        return (
            self.path_key == other.path_key
            and self.size == other.size
            and self.mtime_ns == other.mtime_ns
            and self.scan_started_at == other.scan_started_at
            and self.sha256 == other.sha256
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "path": self.path,
            "size": self.size,
            "mtimeNs": ns_to_json(self.mtime_ns),
            "scanStartedAt": self.scan_started_at,
        }
        if self.sha256 is not None:
            payload["sha256"] = self.sha256
        return payload

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.REPORT_INVALID
        data = _require_mapping(raw, "报告指纹", code)
        # 指纹会嵌进令牌参与授权判断；忽略未知字段等于按不完整的理解执行。
        # 报告文档本身的未知字段由 load_report 容忍（报告 v1 规则）。
        _check_fields(
            data,
            "报告指纹",
            code,
            required={"kind", "path", "size", "mtimeNs", "scanStartedAt"},
            optional={"sha256"},
            tolerate_unknown=False,
        )
        kind = _require_str(data["kind"], "报告指纹.kind", code, max_len=32)
        if kind != KIND_REPORT_FINGERPRINT:
            _fail(code, f"报告指纹 kind 非法: {kind!r}")
        started = data["scanStartedAt"]
        if started is not None:
            started = _require_raw_string(
                started,
                "报告指纹.scanStartedAt",
                code,
                max_len=_MAX_STARTED_AT,
            )
        sha = data.get("sha256")
        if sha is not None:
            sha = _require_digest(sha, "报告指纹.sha256", code)
        return cls(
            path=_validate_abs_path(data["path"], "报告指纹.path", code),
            size=_require_int(data["size"], "报告指纹.size", code),
            mtime_ns=_require_ns(data["mtimeNs"], "报告指纹.mtimeNs", code),
            scan_started_at=started,
            sha256=sha,
        )


@dataclass(frozen=True, slots=True)
class PayloadEntry:
    """隔离区 payload 的一行；排序键与摘要输入都由契约固定。"""

    relpath: str
    size: int
    mtime_ns: int
    nlink: int
    identity: str

    def __post_init__(self) -> None:
        code = ErrorCode.TRASH_CHANGED
        _validate_relpath(self.relpath, "payload.relpath", code)
        _require_int(self.size, "payload.size", code)
        _require_int(self.mtime_ns, "payload.mtimeNs", code, minimum=_INT64_MIN, maximum=_INT64_MAX)
        _require_int(self.nlink, "payload.nlink", code, minimum=1)
        _require_str(self.identity, "payload.identity", code, max_len=_MAX_IDENTITY)


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """一个逻辑 manifest：快照 + 可选 journal 合并；journal-only 也要计入。"""

    path: str
    size: int
    mtime_ns: int

    def __post_init__(self) -> None:
        code = ErrorCode.TRASH_CHANGED
        _validate_abs_path(self.path, "manifest.path", code)
        _require_int(self.size, "manifest.size", code)
        _require_int(self.mtime_ns, "manifest.mtimeNs", code, minimum=_INT64_MIN, maximum=_INT64_MAX)


def payload_digest(entries: Iterable[PayloadEntry]) -> str:
    """按 relpath+size+mtimeNs+nlink+identity 排序后摘要；relpath 精确去重。

    不用 Unicode casefold：它会把 ß→ss、İ→i̇ 等不同文件名折叠成同一个键，
    而 NTFS 将它们视为不同文件；误判重复会让整个隔离区无法生成指纹。
    """
    code = ErrorCode.TRASH_CHANGED
    rows = _require_sequence(entries, "payload 行", code)
    seen: set[str] = set()
    decorated: list[tuple[tuple[Any, ...], PayloadEntry]] = []
    for entry in rows:
        if not isinstance(entry, PayloadEntry):
            _fail(code, "payload 行必须是 PayloadEntry")
        if entry.relpath in seen:
            _fail(code, f"payload 含重复 relpath: {entry.relpath}")
        seen.add(entry.relpath)
        sort_key = (entry.relpath, entry.size, entry.mtime_ns, entry.nlink, entry.identity)
        decorated.append((sort_key, entry))
    ordered = [entry for _, entry in sorted(decorated, key=lambda item: item[0])]
    return digest_json(
        [
            {
                "relpath": entry.relpath,
                "size": entry.size,
                "mtimeNs": ns_to_json(entry.mtime_ns),
                "nlink": entry.nlink,
                "identity": entry.identity,
            }
            for entry in ordered
        ]
    )


def manifests_digest(entries: Iterable[ManifestEntry]) -> str:
    """按规范路径+size+mtimeNs 排序后摘要；同一路径的两种大小写写法视为同一份。"""
    code = ErrorCode.TRASH_CHANGED
    rows = _require_sequence(entries, "manifest 行", code)
    seen: set[str] = set()
    decorated: list[tuple[tuple[Any, ...], ManifestEntry]] = []
    for entry in rows:
        if not isinstance(entry, ManifestEntry):
            _fail(code, "manifest 行必须是 ManifestEntry")
        key = _path_key(entry.path)
        if key in seen:
            _fail(code, f"manifest 含重复路径: {entry.path}")
        seen.add(key)
        decorated.append(((key, entry.size, entry.mtime_ns), entry))
    ordered = [entry for _, entry in sorted(decorated, key=lambda item: item[0])]
    return digest_json(
        [
            {
                "path": _path_key(entry.path),
                "size": entry.size,
                "mtimeNs": ns_to_json(entry.mtime_ns),
            }
            for entry in ordered
        ]
    )


@dataclass(frozen=True, slots=True)
class TrashFingerprint:
    path: str
    file_count: int
    bytes: int
    manifest_count: int
    latest_manifest_mtime_ns: int | None
    skipped_links: int
    keep_manifests: bool
    payload_sha256: str
    manifests_sha256: str
    marker_sha256: str
    truncated: bool
    kind: str = KIND_TRASH_FINGERPRINT

    def __post_init__(self) -> None:
        code = ErrorCode.TRASH_CHANGED
        if self.kind != KIND_TRASH_FINGERPRINT:
            _fail(code, f"隔离区指纹 kind 非法: {self.kind!r}")
        _validate_abs_path(self.path, "trash.path", code)
        _require_int(self.file_count, "trash.fileCount", code)
        _require_int(self.bytes, "trash.bytes", code)
        _require_int(self.manifest_count, "trash.manifestCount", code)
        if self.latest_manifest_mtime_ns is None:
            if self.manifest_count != 0:
                _fail(code, "有 manifest 时必须给出 latestManifestMtimeNs")
        else:
            _require_int(
                self.latest_manifest_mtime_ns,
                "trash.latestManifestMtimeNs",
                code,
                minimum=_INT64_MIN,
                maximum=_INT64_MAX,
            )
            if self.manifest_count == 0:
                _fail(code, "没有 manifest 时 latestManifestMtimeNs 必须为 null")
        _require_int(self.skipped_links, "trash.skippedLinks", code)
        _require_bool(self.keep_manifests, "trash.keepManifests", code)
        _require_digest(self.payload_sha256, "trash.payloadSha256", code)
        _require_digest(self.manifests_sha256, "trash.manifestsSha256", code)
        _require_digest(self.marker_sha256, "trash.markerSha256", code)
        _require_bool(self.truncated, "trash.truncated", code)

    @classmethod
    def create(
        cls,
        *,
        path: str,
        payload: Iterable[PayloadEntry],
        manifests: Iterable[ManifestEntry],
        marker_sha256: str,
        allocated_bytes: int,
        skipped_links: int = 0,
        keep_manifests: bool = True,
        truncated: bool = False,
    ) -> Self:
        payload_rows = _require_sequence(payload, "payload", ErrorCode.TRASH_CHANGED)
        manifest_rows = _require_sequence(manifests, "manifests", ErrorCode.TRASH_CHANGED)
        for entry in payload_rows:
            if not isinstance(entry, PayloadEntry):
                _fail(ErrorCode.TRASH_CHANGED, "payload 必须是 PayloadEntry")
        for entry in manifest_rows:
            if not isinstance(entry, ManifestEntry):
                _fail(ErrorCode.TRASH_CHANGED, "manifests 必须是 ManifestEntry")
        latest = max((entry.mtime_ns for entry in manifest_rows), default=None)
        return cls(
            path=path,
            file_count=len(payload_rows),
            bytes=allocated_bytes,
            manifest_count=len(manifest_rows),
            latest_manifest_mtime_ns=latest,
            skipped_links=skipped_links,
            keep_manifests=keep_manifests,
            payload_sha256=payload_digest(payload_rows),
            manifests_sha256=manifests_digest(manifest_rows),
            marker_sha256=marker_sha256,
            truncated=truncated,
        )

    def same_identity(self, other: object) -> bool:
        """还原令牌只比较隔离区身份：无关批次新增文件不应阻止恢复已选 manifest。"""
        if not isinstance(other, TrashFingerprint):
            return False
        if self.truncated or other.truncated:
            return False
        return canonical(self.path) == canonical(other.path) and self.marker_sha256 == other.marker_sha256

    def same_as(self, other: object) -> bool:
        if not isinstance(other, TrashFingerprint):
            return False
        # 任一侧枚举不完整就不能算「同一份状态」：截断的指纹即使摘要相同，
        # 也可能漏掉尚未枚举到的文件，不能据此执行还原/清空。
        if self.truncated or other.truncated:
            return False
        return (
            canonical(self.path) == canonical(other.path)
            and self.file_count == other.file_count
            and self.bytes == other.bytes
            and self.manifest_count == other.manifest_count
            and self.latest_manifest_mtime_ns == other.latest_manifest_mtime_ns
            and self.skipped_links == other.skipped_links
            and self.keep_manifests == other.keep_manifests
            and self.payload_sha256 == other.payload_sha256
            and self.manifests_sha256 == other.manifests_sha256
            and self.marker_sha256 == other.marker_sha256
            and self.truncated == other.truncated
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "fileCount": self.file_count,
            "bytes": self.bytes,
            "manifestCount": self.manifest_count,
            "latestManifestMtimeNs": (
                None if self.latest_manifest_mtime_ns is None else ns_to_json(self.latest_manifest_mtime_ns)
            ),
            "skippedLinks": self.skipped_links,
            "keepManifests": self.keep_manifests,
            "payloadSha256": self.payload_sha256,
            "manifestsSha256": self.manifests_sha256,
            "markerSha256": self.marker_sha256,
            "truncated": self.truncated,
        }

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.TRASH_CHANGED
        data = _require_mapping(raw, "隔离区指纹", code)
        _check_fields(
            data,
            "隔离区指纹",
            code,
            required={
                "kind",
                "path",
                "fileCount",
                "bytes",
                "manifestCount",
                "latestManifestMtimeNs",
                "skippedLinks",
                "keepManifests",
                "payloadSha256",
                "manifestsSha256",
                "markerSha256",
                "truncated",
            },
            # 隔离区指纹会授权还原/清空；未知字段可能是新增的安全标志，
            # 静默忽略等于按不完整的理解执行不可逆动作，必须 fail-closed。
            tolerate_unknown=False,
        )
        kind = _require_str(data["kind"], "隔离区指纹.kind", code, max_len=32)
        if kind != KIND_TRASH_FINGERPRINT:
            _fail(code, f"隔离区指纹 kind 非法: {kind!r}")
        latest = data["latestManifestMtimeNs"]
        if latest is not None:
            latest = _require_ns(latest, "隔离区指纹.latestManifestMtimeNs", code)
        return cls(
            path=_validate_abs_path(data["path"], "隔离区指纹.path", code),
            file_count=_require_int(data["fileCount"], "隔离区指纹.fileCount", code),
            bytes=_require_int(data["bytes"], "隔离区指纹.bytes", code),
            manifest_count=_require_int(data["manifestCount"], "隔离区指纹.manifestCount", code),
            latest_manifest_mtime_ns=latest,
            skipped_links=_require_int(data["skippedLinks"], "隔离区指纹.skippedLinks", code),
            keep_manifests=_require_bool(data["keepManifests"], "隔离区指纹.keepManifests", code),
            payload_sha256=_require_digest(data["payloadSha256"], "隔离区指纹.payloadSha256", code),
            manifests_sha256=_require_digest(data["manifestsSha256"], "隔离区指纹.manifestsSha256", code),
            marker_sha256=_require_digest(data["markerSha256"], "隔离区指纹.markerSha256", code),
            truncated=_require_bool(data["truncated"], "隔离区指纹.truncated", code),
        )


def _policy_path_entries(paths: object, label: str) -> tuple[str, ...]:
    # 策略摘要只描述「配置写了什么」：用纯路径键（不 realpath），
    # 否则 junction/短名解析变化会让同一份配置在预览与执行间 409。
    # 真正的保护判定在 M6/M2 执行层用 safety.canonical 做。
    values = {
        _path_key(_validate_abs_path(path, label, ErrorCode.CONFIG_INVALID))
        for path in _require_sequence(paths, label, ErrorCode.CONFIG_INVALID)
    }
    return tuple(sorted(values))


@dataclass(frozen=True, slots=True)
class ProtectionVersion:
    enabled: bool
    policy_sha256: str
    builtin_version: int
    schema_version: int = PROTECTION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        code = ErrorCode.CONFIG_INVALID
        _require_int(self.schema_version, "protection.schemaVersion", code, minimum=1)
        if self.schema_version != PROTECTION_SCHEMA_VERSION:
            _fail(code, f"保护策略 schemaVersion 不支持: {self.schema_version}")
        _require_bool(self.enabled, "protection.enabled", code)
        _require_digest(self.policy_sha256, "protection.policySha256", code)
        _require_int(self.builtin_version, "protection.builtinVersion", code, minimum=1)

    @classmethod
    def create(
        cls,
        *,
        enabled: bool,
        soft: Iterable[str] = (),
        scan_skip: Iterable[str] = (),
        exempt: Iterable[str] = (),
        builtin_version: int = BUILTIN_PROTECTION_VERSION,
    ) -> Self:
        code = ErrorCode.CONFIG_INVALID
        _require_bool(enabled, "protection.enabled", code)
        _require_int(builtin_version, "protection.builtinVersion", code, minimum=1)
        soft_list = _policy_path_entries(soft, "protection.soft")
        skip_list = _policy_path_entries(scan_skip, "protection.scanSkip")
        exempt_list = _policy_path_entries(exempt, "protection.exempt")
        payload = {
            "builtinVersion": builtin_version,
            "exempt": list(exempt_list),
            "scanSkip": list(skip_list),
            "soft": list(soft_list),
        }
        return cls(
            enabled=enabled,
            policy_sha256=_digest_or_fail(payload, code),
            builtin_version=builtin_version,
        )

    def same_as(self, other: object) -> bool:
        if not isinstance(other, ProtectionVersion):
            return False
        return (
            self.schema_version == other.schema_version
            and self.enabled == other.enabled
            and self.policy_sha256 == other.policy_sha256
            and self.builtin_version == other.builtin_version
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "enabled": self.enabled,
            "policySha256": self.policy_sha256,
            "builtinVersion": self.builtin_version,
        }

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.CONFIG_INVALID
        data = _require_mapping(raw, "保护版本", code)
        _check_fields(
            data,
            "保护版本",
            code,
            required={"schemaVersion", "enabled", "policySha256", "builtinVersion"},
            tolerate_unknown=False,
        )
        return cls(
            schema_version=_require_int(data["schemaVersion"], "保护版本.schemaVersion", code, minimum=1),
            enabled=_require_bool(data["enabled"], "保护版本.enabled", code),
            policy_sha256=_require_digest(data["policySha256"], "保护版本.policySha256", code),
            builtin_version=_require_int(data["builtinVersion"], "保护版本.builtinVersion", code, minimum=1),
        )


def _normalize_paths(
    paths: Iterable[str],
    label: str,
    code: ErrorCode,
    *,
    require_sorted: bool,
) -> tuple[str, ...]:
    # 令牌解析不能依赖 live 文件系统：用纯路径键排序/去重，
    # junction/短名变化只应影响执行层的 canonical 安全判定，不应让未篡改的令牌失效。
    values = tuple(paths)
    for path in values:
        _validate_abs_path(path, label, code)
    keys = [_path_key(path) for path in values]
    if len(set(keys)) != len(keys):
        _fail(code, f"{label} 含重复路径")
    if require_sorted and keys != sorted(keys):
        _fail(code, f"{label} 必须按 normcase(abspath) 升序排列")
    return tuple(sorted(values, key=_path_key))


@dataclass(frozen=True, slots=True)
class PlanItem:
    group_id: int
    keep_path: str

    def __post_init__(self) -> None:
        code = ErrorCode.PLAN_CHANGED
        _require_int(self.group_id, "items.groupId", code, minimum=1)
        _validate_abs_path(self.keep_path, "items.keepPath", code)

    def to_dict(self) -> dict[str, Any]:
        return {"groupId": self.group_id, "keepPath": self.keep_path}

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.PLAN_CHANGED
        data = _require_mapping(raw, "items[]", code)
        _check_fields(data, "items[]", code, required={"groupId", "keepPath"}, tolerate_unknown=False)
        return cls(
            group_id=_require_int(data["groupId"], "items[].groupId", code, minimum=1),
            keep_path=_validate_abs_path(data["keepPath"], "items[].keepPath", code),
        )


@dataclass(frozen=True, slots=True)
class PlanGroup:
    group_id: int
    keep_paths: tuple[str, ...]
    removals: tuple[str, ...]
    skipped: str | None

    def __post_init__(self) -> None:
        code = ErrorCode.PLAN_CHANGED
        _require_int(self.group_id, "groups.groupId", code, minimum=1)
        if not isinstance(self.keep_paths, (list, tuple)):
            _fail(code, "groups.keepPaths 必须是路径数组")
        if not isinstance(self.removals, (list, tuple)):
            _fail(code, "groups.removals 必须是路径数组")
        # 构造入口宽容顺序：M4 按报告顺序构造，PlanToken.create 负责整体规整；
        # wire 的乱序由 from_dict 的 require_sorted 检查拒绝。
        keep = _normalize_paths(self.keep_paths, "groups.keepPaths", code, require_sorted=False)
        removals = _normalize_paths(self.removals, "groups.removals", code, require_sorted=False)
        object.__setattr__(self, "keep_paths", keep)
        object.__setattr__(self, "removals", removals)
        if self.skipped is not None:
            skipped = _require_str(self.skipped, "groups.skipped", code, max_len=_MAX_REASON)
            object.__setattr__(self, "skipped", skipped)
            if keep or removals:
                _fail(code, "被跳过的组不能同时给出 keepPaths/removals")
        elif not keep or not removals:
            _fail(code, "可执行的组必须同时有 keepPaths 与 removals")
        keep_keys = {_path_key(path) for path in self.keep_paths}
        if any(_path_key(path) in keep_keys for path in self.removals):
            _fail(code, "同一路径不能同时出现在 keepPaths 与 removals")

    def to_dict(self) -> dict[str, Any]:
        return {
            "groupId": self.group_id,
            "keepPaths": list(self.keep_paths),
            "removals": list(self.removals),
            "skipped": self.skipped,
        }

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.PLAN_CHANGED
        data = _require_mapping(raw, "groups[]", code)
        _check_fields(
            data,
            "groups[]",
            code,
            required={"groupId", "keepPaths", "removals", "skipped"},
            tolerate_unknown=False,
        )
        skipped = data["skipped"]
        if skipped is not None:
            skipped = _require_str(skipped, "groups[].skipped", code, max_len=_MAX_REASON)
        keep_paths = _require_list(data["keepPaths"], "groups[].keepPaths", code)
        removals = _require_list(data["removals"], "groups[].removals", code)
        keep_values = tuple(_validate_abs_path(path, "groups[].keepPaths", code) for path in keep_paths)
        removal_values = tuple(_validate_abs_path(path, "groups[].removals", code) for path in removals)
        # wire 令牌必须已经是规范顺序；构造器会规整，所以这里先对原始顺序校验。
        _normalize_paths(keep_values, "groups[].keepPaths", code, require_sorted=True)
        _normalize_paths(removal_values, "groups[].removals", code, require_sorted=True)
        return cls(
            group_id=_require_int(data["groupId"], "groups[].groupId", code, minimum=1),
            keep_paths=keep_values,
            removals=removal_values,
            skipped=skipped,
        )


def _plan_token_payload(
    version: int,
    kind: str,
    report: ReportFingerprint,
    protection: ProtectionVersion,
    policy: str,
    items: tuple[PlanItem, ...],
    groups: tuple[PlanGroup, ...],
    previewed_at: str,
) -> dict[str, Any]:
    return {
        "version": version,
        "kind": kind,
        "report": report.to_dict(),
        "protection": protection.to_dict(),
        "policy": policy,
        "items": [item.to_dict() for item in items],
        "groups": [group.to_dict() for group in groups],
        "previewedAt": previewed_at,
    }


@dataclass(frozen=True, slots=True)
class PlanToken:
    report: ReportFingerprint
    protection: ProtectionVersion
    policy: str
    items: tuple[PlanItem, ...]
    groups: tuple[PlanGroup, ...]
    previewed_at: str
    digest: str
    version: int = CONTRACT_VERSION
    kind: str = KIND_PLAN_TOKEN

    def __post_init__(self) -> None:
        code = ErrorCode.PLAN_CHANGED
        _require_int(self.version, "version", code, minimum=1)
        if self.version != CONTRACT_VERSION:
            _fail(code, f"计划令牌 version 不支持: {self.version!r}")
        if self.kind != KIND_PLAN_TOKEN:
            _fail(code, f"计划令牌 kind 非法: {self.kind!r}")
        if not isinstance(self.report, ReportFingerprint):
            _fail(code, "计划令牌缺报告指纹")
        if not isinstance(self.protection, ProtectionVersion):
            _fail(code, "计划令牌缺保护版本")
        _require_policy(self.policy, code)
        if not isinstance(self.items, (list, tuple)):
            _fail(code, "items 必须是数组")
        if not isinstance(self.groups, (list, tuple)):
            _fail(code, "groups 必须是数组")
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "groups", tuple(self.groups))
        if not all(isinstance(item, PlanItem) for item in self.items):
            _fail(code, "items 含非法元素")
        if not all(isinstance(group, PlanGroup) for group in self.groups):
            _fail(code, "groups 含非法元素")
        if not 1 <= len(self.items) <= MAX_TOKEN_GROUPS:
            _fail(code, f"items 数量必须在 1..{MAX_TOKEN_GROUPS} 之间")
        if len(self.groups) != len(self.items):
            _fail(code, "items 与 groups 的组数必须一致")
        item_ids = [item.group_id for item in self.items]
        if len(set(item_ids)) != len(item_ids) or item_ids != sorted(item_ids):
            _fail(code, "items 必须按 groupId 严格升序且不重复")
        group_ids = [group.group_id for group in self.groups]
        if group_ids != item_ids:
            _fail(code, "items 与 groups 的 groupId 必须逐一对应")
        for item, group in zip(self.items, self.groups, strict=True):
            if group.skipped is None:
                if _path_key(item.keep_path) not in {_path_key(path) for path in group.keep_paths}:
                    _fail(code, f"组 {group.group_id} 的 keepPath 不在 keepPaths 中")
        seen: set[str] = set()
        total = 0
        for group in self.groups:
            for path in (*group.keep_paths, *group.removals):
                key = _path_key(path)
                if key in seen:
                    _fail(code, f"同一路径出现在多个组/角色中: {path}")
                seen.add(key)
                total += 1
        if total > MAX_TOKEN_PATHS:
            _fail(code, f"令牌路径总数超过 {MAX_TOKEN_PATHS}")
        _require_aware_iso(self.previewed_at, "previewedAt", code)
        # 直接构造（绕过 create）时也要与 from_dict 的折算一致，否则
        # to_dict -> from_dict 会把一个未篡改的令牌判成 plan_changed。
        object.__setattr__(
            self,
            "previewed_at",
            _normalize_timestamp(self.previewed_at, "previewedAt", code),
        )
        _require_digest(self.digest, "digest", code)
        expected = self._compute_digest()
        if not hmac.compare_digest(self.digest, expected):
            _fail(
                code,
                "计划令牌摘要不匹配，计划已变化，请重新预览",
                current={"expected": expected},
            )

    def _compute_digest(self) -> str:
        return digest_json(
            _plan_token_payload(
                self.version,
                self.kind,
                self.report,
                self.protection,
                self.policy,
                self.items,
                self.groups,
                self.previewed_at,
            )
        )

    @classmethod
    def create(
        cls,
        *,
        report: ReportFingerprint,
        protection: ProtectionVersion,
        policy: str,
        items: Iterable[PlanItem],
        groups: Iterable[PlanGroup],
        previewed_at: datetime | str,
    ) -> Self:
        code = ErrorCode.PLAN_CHANGED
        if not isinstance(report, ReportFingerprint):
            _fail(code, "create 需要 ReportFingerprint")
        if not isinstance(protection, ProtectionVersion):
            _fail(code, "create 需要 ProtectionVersion")
        item_rows = _require_sequence(items, "items", code)
        group_rows = _require_sequence(groups, "groups", code)
        for item in item_rows:
            if not isinstance(item, PlanItem):
                _fail(code, "items 必须是 PlanItem")
        for group in group_rows:
            if not isinstance(group, PlanGroup):
                _fail(code, "groups 必须是 PlanGroup")
        normalized_items = tuple(sorted(item_rows, key=lambda item: item.group_id))
        normalized_groups = tuple(
            sorted(
                (
                    PlanGroup(
                        group_id=group.group_id,
                        keep_paths=tuple(sorted(group.keep_paths, key=_path_key)),
                        removals=tuple(sorted(group.removals, key=_path_key)),
                        skipped=group.skipped,
                    )
                    for group in group_rows
                ),
                key=lambda group: group.group_id,
            )
        )
        previewed_at = _normalize_timestamp(previewed_at, "previewedAt", code)
        _require_policy(policy, code)
        digest = _digest_or_fail(
            _plan_token_payload(
                CONTRACT_VERSION,
                KIND_PLAN_TOKEN,
                report,
                protection,
                policy,
                normalized_items,
                normalized_groups,
                previewed_at,
            ),
            code,
        )
        return cls(
            report=report,
            protection=protection,
            policy=policy,
            items=normalized_items,
            groups=normalized_groups,
            previewed_at=previewed_at,
            digest=digest,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = _plan_token_payload(
            self.version,
            self.kind,
            self.report,
            self.protection,
            self.policy,
            self.items,
            self.groups,
            self.previewed_at,
        )
        payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.PLAN_CHANGED
        data = _require_mapping(raw, "计划令牌", code)
        _check_fields(
            data,
            "计划令牌",
            code,
            required={
                "version",
                "kind",
                "report",
                "protection",
                "policy",
                "items",
                "groups",
                "previewedAt",
                "digest",
            },
            tolerate_unknown=False,
        )
        try:
            report = ReportFingerprint.from_dict(data["report"])
        except ContractError as exc:
            raise ContractError(code, f"计划令牌中的报告指纹无效: {exc.message}") from exc
        try:
            protection = ProtectionVersion.from_dict(data["protection"])
        except ContractError as exc:
            raise ContractError(code, f"计划令牌中的保护版本无效: {exc.message}") from exc
        items_raw = _require_list(data["items"], "items", code)
        groups_raw = _require_list(data["groups"], "groups", code)
        try:
            items = tuple(PlanItem.from_dict(item) for item in items_raw)
            groups = tuple(PlanGroup.from_dict(group) for group in groups_raw)
        except ContractError as exc:
            raise ContractError(code, exc.message, current=exc.current) from exc
        return cls(
            report=report,
            protection=protection,
            policy=_require_str(data["policy"], "policy", code, max_len=_MAX_POLICY),
            items=items,
            groups=groups,
            previewed_at=_normalize_timestamp(data["previewedAt"], "previewedAt", code),
            digest=_require_digest(data["digest"], "digest", code),
            version=_require_int(data["version"], "version", code, minimum=1),
            kind=_require_str(data["kind"], "kind", code, max_len=32),
        )


def _restore_token_payload(
    version: int,
    kind: str,
    report: ReportFingerprint,
    trash: TrashFingerprint,
    manifest_signature: str,
    on_conflict: str,
    effective_group_ids: tuple[int, ...],
    preview_digest: str,
    issued_at: str,
) -> dict[str, Any]:
    return {
        "version": version,
        "kind": kind,
        "report": report.to_dict(),
        "trash": trash.to_dict(),
        "manifestSignature": manifest_signature,
        "onConflict": on_conflict,
        "effectiveGroupIds": list(effective_group_ids),
        "previewDigest": preview_digest,
        "issuedAt": issued_at,
    }


@dataclass(frozen=True, slots=True)
class RestoreToken:
    report: ReportFingerprint
    trash: TrashFingerprint
    manifest_signature: str
    on_conflict: str
    effective_group_ids: tuple[int, ...]
    preview_digest: str
    issued_at: str
    digest: str
    version: int = CONTRACT_VERSION
    kind: str = KIND_RESTORE_TOKEN

    def __post_init__(self) -> None:
        code = ErrorCode.RESTORE_CHANGED
        _require_int(self.version, "version", code, minimum=1)
        if self.version != CONTRACT_VERSION:
            _fail(code, f"还原令牌 version 不支持: {self.version!r}")
        if self.kind != KIND_RESTORE_TOKEN:
            _fail(code, f"还原令牌 kind 非法: {self.kind!r}")
        if not isinstance(self.report, ReportFingerprint):
            _fail(code, "还原令牌缺报告指纹")
        if not isinstance(self.trash, TrashFingerprint):
            _fail(code, "还原令牌缺隔离区指纹")
        if self.trash.truncated:
            _fail(code, "隔离区枚举被截断，不能签发/执行还原令牌")
        _require_digest(self.manifest_signature, "manifestSignature", code)
        _require_conflict_mode(self.on_conflict, code)
        if not isinstance(self.effective_group_ids, (list, tuple)):
            _fail(code, "effectiveGroupIds 必须是数组")
        object.__setattr__(self, "effective_group_ids", tuple(self.effective_group_ids))
        ids = self.effective_group_ids
        if not all(isinstance(group_id, int) and not isinstance(group_id, bool) for group_id in ids):
            _fail(code, "effectiveGroupIds 含非整数值")
        if not 1 <= len(ids) <= MAX_TOKEN_GROUPS:
            _fail(code, f"effectiveGroupIds 数量必须在 1..{MAX_TOKEN_GROUPS} 之间")
        if len(set(ids)) != len(ids) or list(ids) != sorted(ids):
            _fail(code, "effectiveGroupIds 必须严格升序且不重复")
        for group_id in ids:
            _require_int(group_id, "effectiveGroupIds[]", code, minimum=1)
        _require_digest(self.preview_digest, "previewDigest", code)
        _require_aware_iso(self.issued_at, "issuedAt", code)
        object.__setattr__(
            self,
            "issued_at",
            _normalize_timestamp(self.issued_at, "issuedAt", code),
        )
        _require_digest(self.digest, "digest", code)
        expected = self._compute_digest()
        if not hmac.compare_digest(self.digest, expected):
            _fail(
                code,
                "还原令牌摘要不匹配，隔离区或计划已变化，请重新预览",
                current={"expected": expected},
            )

    def _compute_digest(self) -> str:
        return digest_json(
            _restore_token_payload(
                self.version,
                self.kind,
                self.report,
                self.trash,
                self.manifest_signature,
                self.on_conflict,
                self.effective_group_ids,
                self.preview_digest,
                self.issued_at,
            )
        )

    @classmethod
    def create(
        cls,
        *,
        report: ReportFingerprint,
        trash: TrashFingerprint,
        manifest_signature: str,
        on_conflict: str,
        effective_group_ids: Iterable[int],
        preview_digest: str,
        issued_at: datetime | str,
    ) -> Self:
        code = ErrorCode.RESTORE_CHANGED
        if not isinstance(report, ReportFingerprint):
            _fail(code, "create 需要 ReportFingerprint")
        if not isinstance(trash, TrashFingerprint):
            _fail(code, "create 需要 TrashFingerprint")
        raw_ids = _require_sequence(effective_group_ids, "effectiveGroupIds", code)
        for group_id in raw_ids:
            _require_int(group_id, "effectiveGroupIds[]", code, minimum=1)
        ids = tuple(sorted(raw_ids))
        issued_at = _normalize_timestamp(issued_at, "issuedAt", code)
        _require_digest(manifest_signature, "manifestSignature", code)
        _require_conflict_mode(on_conflict, code)
        _require_digest(preview_digest, "previewDigest", code)
        digest = _digest_or_fail(
            _restore_token_payload(
                CONTRACT_VERSION,
                KIND_RESTORE_TOKEN,
                report,
                trash,
                manifest_signature,
                on_conflict,
                ids,
                preview_digest,
                issued_at,
            ),
            code,
        )
        return cls(
            report=report,
            trash=trash,
            manifest_signature=manifest_signature,
            on_conflict=on_conflict,
            effective_group_ids=ids,
            preview_digest=preview_digest,
            issued_at=issued_at,
            digest=digest,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = _restore_token_payload(
            self.version,
            self.kind,
            self.report,
            self.trash,
            self.manifest_signature,
            self.on_conflict,
            self.effective_group_ids,
            self.preview_digest,
            self.issued_at,
        )
        payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        code = ErrorCode.RESTORE_CHANGED
        data = _require_mapping(raw, "还原令牌", code)
        _check_fields(
            data,
            "还原令牌",
            code,
            required={
                "version",
                "kind",
                "report",
                "trash",
                "manifestSignature",
                "onConflict",
                "effectiveGroupIds",
                "previewDigest",
                "issuedAt",
                "digest",
            },
            tolerate_unknown=False,
        )
        try:
            report = ReportFingerprint.from_dict(data["report"])
        except ContractError as exc:
            raise ContractError(code, f"还原令牌中的报告指纹无效: {exc.message}") from exc
        try:
            trash = TrashFingerprint.from_dict(data["trash"])
        except ContractError as exc:
            raise ContractError(code, f"还原令牌中的隔离区指纹无效: {exc.message}") from exc
        ids_raw = _require_list(data["effectiveGroupIds"], "effectiveGroupIds", code)
        ids = tuple(_require_int(value, "effectiveGroupIds[]", code, minimum=1) for value in ids_raw)
        return cls(
            report=report,
            trash=trash,
            manifest_signature=_require_digest(data["manifestSignature"], "manifestSignature", code),
            on_conflict=_require_str(data["onConflict"], "onConflict", code, max_len=16),
            effective_group_ids=ids,
            preview_digest=_require_digest(data["previewDigest"], "previewDigest", code),
            issued_at=_normalize_timestamp(data["issuedAt"], "issuedAt", code),
            digest=_require_digest(data["digest"], "digest", code),
            version=_require_int(data["version"], "version", code, minimum=1),
            kind=_require_str(data["kind"], "kind", code, max_len=32),
        )


__all__ = [
    "BUILTIN_PROTECTION_VERSION",
    "COVERAGE_PARTITIONS",
    "COVERAGE_TOTAL_KEY",
    "CONTRACT_VERSION",
    "ContractError",
    "ERROR_CODES",
    "ERROR_HTTP_STATUS",
    "ErrorCode",
    "FRESHNESS_AGE_UNKNOWN",
    "FRESHNESS_EXPIRED",
    "FRESHNESS_FRESH",
    "KIND_PLAN_TOKEN",
    "KIND_REPORT_FINGERPRINT",
    "KIND_RESTORE_TOKEN",
    "KIND_TRASH_FINGERPRINT",
    "MAX_TOKEN_GROUPS",
    "MAX_TOKEN_PATHS",
    "ManifestEntry",
    "PLAN_TOKEN_TTL_SECONDS",
    "PROTECTION_SCHEMA_VERSION",
    "PayloadEntry",
    "PlanGroup",
    "PlanItem",
    "PlanToken",
    "ProtectionVersion",
    "REPORT_MAX_AGE_SECONDS",
    "REPORT_SHA256_MAX_BYTES",
    "RESTORE_CONFLICT_MODES",
    "ReportFingerprint",
    "RestoreToken",
    "TrashFingerprint",
    "canonical_json",
    "coverage_total",
    "digest_json",
    "error_body",
    "manifests_digest",
    "ns_from_json",
    "ns_to_json",
    "payload_digest",
    "report_age_seconds",
    "report_freshness",
    "report_path_key",
    "sha256_digest",
    "validate_coverage",
]
