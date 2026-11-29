"""报告目录索引：只读列出「最近结果」，供前端在刷新后重新加载。

只读 ``reportDir`` 这一层、只认 ``*.json``、排除 ``*.state.json``。索引只给
文件元数据，不解析报告内容：解析要读整份 JSON，几万组的报告会让首屏变慢，
而用户此刻需要的只是「哪几份结果还在、什么时候扫的」。
"""

from __future__ import annotations

import os
from pathlib import Path

from ..contracts import ns_to_json
from ..report_state import STATE_SUFFIX
from ..units import iso_from_mtime

#: 默认返回多少份；上限防止有人手工把 ``limit`` 调到几万。
DEFAULT_REPORT_LIMIT = 20
MAX_REPORT_LIMIT = 200
#: 枚举上限：先排序再截断，所以要 stat 全部条目。reportDir 被指到几万文件
#: 的目录时，没有上限就会把整个请求卡住；超出部分标记 truncated。
MAX_SCAN_ENTRIES = 5000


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
    payload["reports"] = [
        {
            "path": path,
            "name": name,
            "size": size,
            # mtimeNs 与报告指纹一样走十进制字符串：超过 2^53 的纳秒
            # 以 JSON 数字进入浏览器会悄悄丢位。
            "mtimeNs": ns_to_json(mtime_ns),
            "modifiedAt": _modified_at(mtime_ns),
        }
        for mtime_ns, name, path, size in rows[:bounded]
    ]
    return payload


__all__ = [
    "DEFAULT_REPORT_LIMIT",
    "MAX_REPORT_LIMIT",
    "MAX_SCAN_ENTRIES",
    "list_reports",
]
