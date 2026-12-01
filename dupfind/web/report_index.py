"""报告目录索引与删除：列出「报告历史」，并安全地删除报告文件。

只读 ``reportDir`` 这一层、只认 ``*.json``、排除 ``*.state.json``。索引只读
每份报告的**文件前缀**（``scan`` 对象在顶层对象的最前面），不解析整份 JSON：
解析要读全部组，几万组的报告会让首屏变慢，而用户此刻需要的只是「哪几份
结果还在、什么时候扫的、扫出了什么」。旧报告没有 ``scan.summary`` 时组数
显示为未知，绝不为了凑数字去整份解析。

删除是安全边界：只允许删除 ``reportDir`` 的**直接子文件**，路径按
``safety.canonical`` 规约后必须仍落在报告目录内；符号链接 / junction 一律
拒绝（防止「删链接」变成「删链接指向的真实文件」）。删除只动报告文件与它
自己的 ``.state.json``，不碰隔离区 —— 隔离区里的文件仍可还原。
"""

from __future__ import annotations

import json
import ntpath
import os
import stat
from pathlib import Path
from typing import Any

from ..contracts import (
    FRESHNESS_FRESH,
    ContractError,
    ErrorCode,
    ns_to_json,
    report_freshness,
)
from ..models import FILE_ATTRIBUTE_REPARSE_POINT
from ..report_state import STATE_SUFFIX, summarize_recorded_states
from ..safety import canonical
from ..units import iso_from_mtime
from ..win32 import remove_file

#: 默认返回多少份；上限防止有人手工把 ``limit`` 调到几万。
DEFAULT_REPORT_LIMIT = 20
MAX_REPORT_LIMIT = 200
#: 枚举上限：先排序再截断，所以要 stat 全部条目。reportDir 被指到几万文件
#: 的目录时，没有上限就会把整个请求卡住；超出部分标记 truncated。
MAX_SCAN_ENTRIES = 5000
#: 每份报告最多读多少字节来取 ``scan`` 元数据。``scan`` 位于顶层对象最前面
#: （version 之后），含 options/exclusions/coverage 也只有几 KB～几十 KB；
#: 256 KiB 足够覆盖异常大的排除清单，又不至于让列表变成「读 20 份报告」。
META_HEAD_BYTES = 256 * 1024
#: 读取 ``.state.json`` 的上限：状态文件只有几 MB，超过这个大小说明文件异常，
#: 不为了一个列表数字去读它。
STATE_MAX_BYTES = 4 * 1024 * 1024


def _report_rows(directory: Path) -> tuple[list[tuple[int, str, str, int]], bool]:
    """枚举报告文件，返回 ``(rows, truncated)``；不递归、不跟随重解析点。

    上限计的是**遍历过的目录项**，不是命中的报告数：目录里塞了十万个
    ``.tmp``/``.state.json`` 时，只限制命中数等于没限制。
    """
    rows: list[tuple[int, str, str, int]] = []
    truncated = False
    visited = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            visited += 1
            if visited > MAX_SCAN_ENTRIES:
                truncated = True
                break
            name = entry.name
            lowered = name.lower()
            if not lowered.endswith(".json") or lowered.endswith(STATE_SUFFIX):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                info = entry.stat(follow_symlinks=False)
            except OSError:
                # 索引是便利功能：单个文件读不到不该让整个列表 500
                continue
            rows.append((int(info.st_mtime_ns), name, entry.path, int(info.st_size)))
    # 同一纳秒内落盘的两份报告按文件名兜底，保证顺序稳定
    rows.sort(key=lambda row: (-row[0], row[1]))
    return rows, truncated


def _modified_at(mtime_ns: int) -> str | None:
    """mtime 转本地 ISO；越界值（Windows 上 pre-1970 会抛）返回 null。"""
    try:
        return iso_from_mtime(mtime_ns / 1_000_000_000)
    except (OSError, OverflowError, ValueError):
        return None


def _read_prefix(path: str, limit: int) -> str:
    """读文件前缀并解码。

    截断可能切在多字节字符中间：解码错误只影响尾部（``scan`` 在开头），
    用 ``errors="replace"`` 保留前文，让 JSON 词法器仍能读到 ``scan``。
    """
    with open(path, "rb") as handle:
        data = handle.read(limit)
    return data.decode("utf-8", errors="replace")


def _scan_from_prefix(text: str) -> tuple[dict[str, Any] | None, str]:
    """从顶层对象前缀里取出 ``scan`` 的值，返回 ``(scan, status)``。

    报告是 ``{"version": 1, "scan": {...}, "groups": [...]}``：``scan`` 在
    ``groups`` 之前，前缀里几乎总能读全。``status``：

    * ``ok`` —— 读到了 ``scan`` 对象；
    * ``truncated`` —— 前缀在跳过某个大值（``groups`` 写在 ``scan`` 之前，
      或被手工重排）时用尽，报告本身未必非法，只是没读全；
    * ``invalid`` —— 前缀不是合法 JSON 对象。
    """
    decoder = json.JSONDecoder()
    length = len(text)
    pos = 0

    def skip_space(index: int) -> int:
        while index < length and text[index].isspace():
            index += 1
        return index

    pos = skip_space(pos)
    if pos >= length or text[pos] != "{":
        return None, "invalid"
    pos += 1
    while True:
        pos = skip_space(pos)
        while pos < length and text[pos] == ",":
            pos = skip_space(pos + 1)
        if pos >= length:
            return None, "truncated"
        if text[pos] == "}":
            # 整个顶层对象都读完了仍没有 scan：这不是一份 dupfind 报告
            return None, "invalid"
        try:
            key, pos = decoder.raw_decode(text, pos)
        except ValueError:
            return None, "invalid"
        if not isinstance(key, str):
            return None, "invalid"
        pos = skip_space(pos)
        if pos >= length:
            return None, "truncated"
        if text[pos] != ":":
            return None, "invalid"
        pos = skip_space(pos + 1)
        try:
            if key == "scan":
                value, _ = decoder.raw_decode(text, pos)
                return (value if isinstance(value, dict) else None), "ok"
            _, pos = decoder.raw_decode(text, pos)
        except ValueError:
            # 值本身超出前缀：若还有剩余文本说明是截断，否则是坏 JSON
            return None, "truncated" if pos < length else "invalid"


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_scan_meta(path: str, size: int) -> tuple[dict[str, Any] | None, str]:
    """读取报告的 ``scan`` 对象，返回 ``(scan, status)``。

    ``status``：``ok`` / ``truncated``（前缀没读完，报告未必非法）/
    ``unreadable``（读盘失败）/ ``invalid``（不是合法报告前缀）。后三种都
    不阻止删除 —— 恰恰是坏报告才更需要能删掉。
    """
    limit = min(size, META_HEAD_BYTES) if size > 0 else 0
    try:
        text = _read_prefix(path, limit)
    except OSError:
        return None, "unreadable"
    return _scan_from_prefix(text)


def _history_fields(scan: dict[str, Any] | None, status: str) -> dict[str, object]:
    """把 ``scan`` 对象翻译成列表行字段；缺失/非法字段一律 null，绝不补 0。

    ``status != "ok"`` 时整份元数据都视为未知：``freshness`` 走
    ``age_unknown``，``canClean=false`` —— 与服务端门禁一致（时间不可确认
    就不能清理），不伪造「可用」。
    """
    root: str | None = None
    started_at: str | None = None
    duration_ms: int | None = None
    partial: bool | None = None
    files_scanned: int | None = None
    groups: int | None = None
    confirmed_groups: int | None = None
    savings_bytes: int | None = None
    if scan is not None:
        raw_root = scan.get("root")
        if isinstance(raw_root, str) and raw_root:
            root = raw_root
        raw_started = scan.get("startedAt")
        if isinstance(raw_started, str):
            started_at = raw_started
        if _is_count(scan.get("durationMs")) and int(scan["durationMs"]) >= 0:
            duration_ms = int(scan["durationMs"])
        if isinstance(scan.get("partial"), bool):
            partial = bool(scan["partial"])
        if _is_count(scan.get("filesScanned")) and int(scan["filesScanned"]) >= 0:
            files_scanned = int(scan["filesScanned"])
        summary = scan.get("summary")
        if isinstance(summary, dict):
            if _is_count(summary.get("groups")) and int(summary["groups"]) >= 0:
                groups = int(summary["groups"])
            if _is_count(summary.get("confirmedGroups")) and int(summary["confirmedGroups"]) >= 0:
                confirmed_groups = int(summary["confirmedGroups"])
            if _is_count(summary.get("savingsBytes")) and int(summary["savingsBytes"]) >= 0:
                savings_bytes = int(summary["savingsBytes"])
    freshness = report_freshness(started_at)
    # 与服务端门禁同一判定（snapshot_report.capabilities_for）：partial 或
    # 时效非 fresh 都不能发起清理。partial 未知时保守地判为不可清理。
    can_clean = freshness == FRESHNESS_FRESH and partial is False
    return {
        "root": root,
        "startedAt": started_at,
        "durationMs": duration_ms,
        "partial": partial,
        "filesScanned": files_scanned,
        "groups": groups,
        "confirmedGroups": confirmed_groups,
        "savingsBytes": savings_bytes,
        "freshness": freshness,
        "canClean": can_clean,
        "metadata": status,
        "_identity": {
            "root": root,
            "startedAt": started_at,
            "filesScanned": files_scanned,
            "groups": groups,
        },
    }


def _history_row(path: str, size: int, scan: dict[str, Any] | None, status: str) -> dict[str, object]:
    fields = _history_fields(scan, status)
    identity = fields.pop("_identity")
    # 处置状态摘要只读 ``<report>.state.json``，不扫隔离区 manifest：列表是
    # 首屏功能，逐份报告扫隔离区会把 20 份报告变成 20 次 manifest 枚举。
    # 状态文件缺失/身份不匹配时给 null（「无处置记录」），不冒充「未处理」。
    disposal: dict[str, int] | None = None
    if status == "ok" and isinstance(identity, dict):
        try:
            disposal = summarize_recorded_states(path, identity, max_bytes=STATE_MAX_BYTES)
        except (OSError, ValueError):
            disposal = None
    fields["disposal"] = disposal
    return fields


def list_reports(
    report_dir: str | Path,
    *,
    limit: int = DEFAULT_REPORT_LIMIT,
) -> dict[str, object]:
    """列出 ``report_dir`` 下的报告，按修改时间倒序。

    目录不存在与「存在但没权限」是两种状态，必须分开告诉前端：前者是
    「还没有扫描结果」，后者要提示用户检查目录权限，不能让用户以为扫描
    从未发生过。
    """
    directory = Path(os.path.abspath(str(report_dir)))
    bounded = max(1, min(int(limit), MAX_REPORT_LIMIT))
    payload: dict[str, object] = {
        "reportDir": str(directory),
        "exists": False,
        "readable": False,
        "reason": None,
        "limit": bounded,
        "total": 0,
        "truncated": False,
        "reports": [],
    }
    if not directory.exists():
        payload["reason"] = "not_found"
        return payload
    payload["exists"] = True
    if not directory.is_dir():
        # 路径存在但不是目录：报「不是目录」，不要含糊成「不存在」
        payload["reason"] = "not_a_directory"
        return payload
    try:
        rows, scan_truncated = _report_rows(directory)
    except PermissionError:
        payload["exists"] = True
        payload["reason"] = "permission_denied"
        return payload
    except OSError:
        payload["exists"] = True
        payload["reason"] = "io_error"
        return payload
    payload["exists"] = True
    payload["readable"] = True
    payload["total"] = len(rows)
    payload["truncated"] = scan_truncated or len(rows) > bounded
    reports: list[dict[str, object]] = []
    for mtime_ns, name, path, size in rows[:bounded]:
        scan, status = _read_scan_meta(path, size)
        reports.append(
            {
                "path": path,
                "name": name,
                "size": size,
                # mtimeNs 与报告指纹一样走十进制字符串：超过 2^53 的纳秒
                # 以 JSON 数字进入浏览器会悄悄丢位。
                "mtimeNs": ns_to_json(mtime_ns),
                "modifiedAt": _modified_at(mtime_ns),
                **_history_row(path, size, scan, status),
            }
        )
    payload["reports"] = reports
    return payload


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------


def _is_reparse(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)


def delete_report(report_dir: str | Path, raw_path: str) -> dict[str, object]:
    """删除报告目录内的一个报告文件（连同它自己的 ``.state.json``）。

    安全边界（不满足一律拒绝，不做「顺手修正」）：

    * 必须是 ``.json``，且不是内部 ``.state.json``；
    * 必须是普通文件，符号链接 / junction / 重解析点直接拒绝；
    * 规约后的**父目录**必须等于规约后的报告目录 —— 挡住 ``..``、跨盘、
      junction 逃逸（``reportDir\\link\\x.json`` 的真实路径在别处）；
    * 文件不存在 → ``report_missing``（404）。

    只删除报告文件与它的状态记录，不触碰隔离区：已移入隔离区的文件仍可
    还原，磁盘上的重复文件也不会被改动。
    """
    directory = Path(os.path.abspath(str(report_dir)))
    raw = str(raw_path).strip()
    if not raw:
        raise ContractError(ErrorCode.REPORT_INVALID, "报告路径不能为空")
    target = Path(os.path.abspath(raw))
    name = target.name.lower()
    if target.suffix.lower() != ".json" or name.endswith(STATE_SUFFIX):
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            "只能删除报告 .json 文件",
            current=str(target),
        )
    try:
        info = os.lstat(target)
    except FileNotFoundError as exc:
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不存在: {target}", current=str(target)) from exc
    except OSError as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"无法读取报告: {exc}", current=str(target)) from exc
    if _is_reparse(info):
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            "拒绝删除符号链接/重解析点报告",
            current=str(target),
        )
    if not stat.S_ISREG(info.st_mode):
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不是文件: {target}", current=str(target))
    try:
        dir_key = canonical(str(directory))
        file_key = canonical(str(target))
    except (OSError, ValueError) as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"无法校验报告路径: {exc}", current=str(target)) from exc
    if ntpath.dirname(file_key) != dir_key:
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            "只能删除报告目录内的报告文件",
            current=str(target),
        )
    try:
        remove_file(str(target))
    except FileNotFoundError as exc:
        # lstat 与删除之间被别的窗口删掉：结果相同，但如实报「不存在」
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不存在: {target}", current=str(target)) from exc
    except OSError as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"删除报告失败: {exc}", current=str(target)) from exc
    state_path = Path(str(target) + STATE_SUFFIX)
    state_removed = False
    try:
        if state_path.is_file() and not _is_reparse(os.lstat(state_path)):
            remove_file(str(state_path))
            state_removed = True
    except OSError:
        # 状态文件删不掉不影响「报告已删除」；它不会出现在列表里，身份校验
        # 也会挡住误用。如实返回 stateRemoved=false，不假装清理干净。
        state_removed = False
    return {
        "deleted": True,
        "path": str(target),
        "stateRemoved": state_removed,
        "reportDir": str(directory),
    }


__all__ = [
    "DEFAULT_REPORT_LIMIT",
    "MAX_REPORT_LIMIT",
    "MAX_SCAN_ENTRIES",
    "META_HEAD_BYTES",
    "delete_report",
    "list_reports",
]
