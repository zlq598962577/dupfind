"""restore / empty：把隔离区里的文件放回原位，或清空隔离区。

还原的安全性依赖三件事：

* **崩溃可恢复**：apply 期间每个动作先写 journal 再移动，因此即使进程被杀，
  journal 仍保留完整的动作清单，:func:`load_manifest` 会把它合并进快照；
* **幂等**：目标已不存在、原位置已存在时视为「已还原」，重复执行不会出错；
* **不越界**：只接受 ``dst`` 位于该 manifest 的 trash 目录内的动作、``src``
  不落在系统保护目录的动作，防止一份伪造的 manifest 把任意文件搬来搬去。
"""

from __future__ import annotations

import json
import ntpath
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .console import say
from .contracts import ManifestEntry, PayloadEntry, TrashFingerprint, sha256_digest
from .jsonio import read_json, write_json_atomic
from .models import FILE_ATTRIBUTE_REPARSE_POINT
from .safety import CanonicalCache, canonical, protected_reason
from .trash import (
    TRASH_MARKER_NAME,
    TRASH_MARKER_VERSION,
    TrashError,
    read_trash_marker,
    relative_to_drive,
    trash_marker_path,
    validate_source_path,
    write_trash_marker,
)
from .units import format_size, iso_now
from .win32 import (
    allocated_size,
    file_identity,
    long_path,
    move_file,
    move_file_no_replace,
    remove_file,
    strip_long_prefix,
)

MANIFEST_GLOB = "manifest-*.json"
JOURNAL_SUFFIX = ".journal"
CONFLICT_MODES = ("skip", "rename", "overwrite")
MANIFEST_VERSION = 1
#: 一次还原预览 / 状态回填最多读取多少份 manifest。超过即 truncated：报告级
#: 「还原全部」不能静默漏掉更早的批次 —— 用户会以为已经全部还原。
#: 预览与状态回填必须用**同一个**上限，否则「预览看到 N 批、状态只认 200 批」
#: 会让按钮可点却漏批次。
MANIFEST_SCAN_LIMIT = 500
# dupfind 自己产出的 manifest 命名：manifest-YYYYMMDD-HHMMSS[-N].json
# 必须严格匹配，不能只认 "manifest-" 前缀 —— 否则 `assets/manifest-assets.json`
# 这类无关文件会被当成「这是隔离区」的证据，让 empty 删掉真实目录。
#: NTFS 文件名大小写不敏感：`MANIFEST-….JSON` 也是同一个文件，不能当成 payload。
_MANIFEST_NAME = re.compile(r"^manifest-\d{8}-\d{6}(?:-\d+)?\.json$", re.IGNORECASE)


def _is_journal_name(name: str) -> bool:
    return name.lower().endswith(JOURNAL_SUFFIX)


class RestoreError(RuntimeError):
    """manifest 缺失/损坏，或路径不安全。"""


@dataclass(slots=True)
class Action:
    group_id: int
    src: str
    dst: str
    size: int
    status: str
    error: str | None = None
    #: 处置时的无后缀镜像目标与冲突序号（新格式）。两者都缺省时按旧格式
    #: 的形状校验；只写了其中一个视为不完整记录，拒绝还原。
    dst_base: str | None = None
    conflict_index: int | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.src, self.dst)

    @property
    def has_conflict_record(self) -> bool:
        return self.dst_base is not None or self.conflict_index is not None


@dataclass(slots=True)
class ManifestDocument:
    path: Path
    trash: str
    actions: list[Action] = field(default_factory=list)
    #: 该批动作对应的报告路径（旧版 manifest 可能没有）。用于把处置结果
    #: 回填到报告状态，以及还原后把对应组恢复为「待处理」。
    report: str | None = None

    @property
    def restorable(self) -> list[Action]:
        """待还原的动作。

        ``pending`` 也必须算进来：apply 是「先写 journal(pending) → 移动 →
        标记 completed」，进程在移动之后、标记之前被杀时，journal 里只剩
        pending，但文件其实已经在隔离区了。此时若跳过，文件就永远留在隔离区。

        把 pending 当作可还原是安全的：若移动根本没发生，原位置仍有文件、
        隔离区没有对应文件，:func:`_restore_one` 会走「已还原」分支直接跳过。
        """
        return [action for action in self.actions if action.status in ("completed", "pending")]

    @property
    def already_restored(self) -> list[Action]:
        return [action for action in self.actions if action.status == "restored"]


@dataclass(slots=True)
class RestoreOptions:
    dry_run: bool = True
    on_conflict: str = "skip"
    #: 只处理 ``report`` 字段与该路径匹配的 manifest（绝对路径比较）。
    report: str | None = None
    #: 只处理这些组；``None`` 表示不限制。跨报告组号不唯一，调用方必须
    #: 同时给出 ``report``，否则可能还原另一份报告的同号组。
    group_ids: frozenset[int] | None = None


@dataclass(slots=True)
class RestoreStats:
    restored: int = 0
    restored_bytes: int = 0
    skipped: int = 0
    failed: int = 0
    missing: int = 0
    #: ``restored`` 中「原位置已有文件、隔离区已无文件」的幂等命中；预览
    #: 用 ``restored - already_restored`` 表示真正会移动的文件数。
    already_restored: int = 0
    #: 因报告过滤 / 组过滤跳过的 manifest 与动作数量。
    filtered_manifests: int = 0
    filtered_actions: int = 0
    #: 指定报告过滤时，读不出来且被跳过的 manifest 数量。
    unreadable_manifests: int = 0
    #: manifest 写回失败（文件已还原，但记录仍停在 completed）。
    persist_failures: int = 0
    #: 还原完成后状态文件是否同步成功。失败不影响文件已经还原的事实，
    #: 但调用方要据此提示「页面上的处置状态可能还是旧的」。
    state_synced: bool = True
    sync_errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class EmptyOptions:
    dry_run: bool = True
    keep_manifests: bool = True


@dataclass(slots=True)
class EmptyStats:
    #: 扫描到的 payload（不含 marker/manifest）与预计可释放量。
    scanned_files: int = 0
    scanned_logical_bytes: int = 0
    scanned_allocated_bytes: int = 0
    reclaimable_bytes: int = 0
    #: 成功删除的文件路径数。
    removed_files: int = 0
    #: 真正释放的物理字节：所有链接都删掉且卷上无外部链接才计入。
    removed_bytes: int = 0
    #: 已删除物理文件的实际占用合计（含仍有外部硬链接、实际未释放的部分）。
    removed_allocated_bytes: int = 0
    removed_logical_bytes: int = 0
    #: 仍有外部硬链接、未真正释放的物理文件数与占用。
    shared_files: int = 0
    shared_bytes: int = 0
    #: 拿不到实际占用、退回逻辑大小估算的文件数。
    allocated_unknown_files: int = 0
    kept_manifests: int = 0
    failed: int = 0


@dataclass(slots=True)
class TrashBatch:
    """隔离区里的一个**逻辑批次**：快照 + journal 合并成一行。

    ``size`` 是快照 + journal 的字节和（journal 是崩溃恢复的权威动作来源，
    必须一起算）；``mtime_ns`` 取两者较新值。``journal_only`` 表示快照尚未
    落盘（apply 中途被强杀），这种批次同样必须被列出与还原。
    """

    path: str
    size: int
    mtime_ns: int
    journal_only: bool = False
    actions: int = 0
    report: str | None = None


@dataclass(slots=True)
class TrashInspection:
    """一次完整的隔离区枚举结果（文件系统口径，不按 manifest 汇总）。

    预览、清空、还原、指纹全部从这一个对象派生，保证「看到的」与「算出来的」
    是同一批文件。``truncated`` 表示枚举被上限截断：此时**不允许**签发还原
    令牌或执行清空 —— 未枚举到的文件同样会被 empty 删除。
    """

    root: str
    payload: list[Path]
    manifests: list[Path]
    batches: list[TrashBatch]
    skipped_links: int
    truncated: bool
    #: 每个物理文件的聚合：paths/size/nlink/allocated/unknown/identity
    groups: dict[object, dict[str, Any]]
    unmeasured: int

    @property
    def files(self) -> int:
        return len(self.payload)

    @property
    def allocated_bytes(self) -> int:
        return sum(int(record["allocated"]) for record in self.groups.values())

    @property
    def logical_bytes(self) -> int:
        return sum(int(record["size"]) for record in self.groups.values())

    @property
    def reclaimable_bytes(self) -> int:
        return sum(
            int(record["allocated"])
            for record in self.groups.values()
            if _links_closed(record) and not record["unknown"]
        )

    @property
    def manifest_count(self) -> int:
        return len(self.batches)



# ---------------------------------------------------------------------------
# 读取 manifest
# ---------------------------------------------------------------------------


def _parse_action(raw: Any) -> Action | None:
    if not isinstance(raw, dict):
        return None
    src, dst = raw.get("src"), raw.get("dst")
    if not isinstance(src, str) or not isinstance(dst, str):
        return None
    try:
        size = int(raw.get("size", 0))
    except (TypeError, ValueError):
        size = 0
    try:
        group_id = int(raw.get("groupId", 0) or 0)
    except (TypeError, ValueError):
        # 畸形 manifest 不能让整份记录无法加载；groupId=0 会被状态回填忽略
        group_id = 0
    raw_base = raw.get("dstBase")
    dst_base = raw_base if isinstance(raw_base, str) and raw_base.strip() else None
    raw_index = raw.get("conflictIndex")
    # bool 是 int 的子类，True 不能被当成序号 1
    if isinstance(raw_index, bool) or not isinstance(raw_index, int) or raw_index < 0:
        conflict_index: int | None = None
    else:
        conflict_index = raw_index
    return Action(
        group_id=group_id,
        src=src,
        dst=dst,
        size=size,
        status=str(raw.get("status", "pending")),
        error=raw.get("error") if isinstance(raw.get("error"), str) else None,
        dst_base=dst_base,
        conflict_index=conflict_index,
    )


def _collect_snapshot(data: Any) -> dict[tuple[str, str], Action]:
    if not isinstance(data, dict):
        return {}
    actions = data.get("actions")
    if not isinstance(actions, list):
        return {}
    result: dict[tuple[str, str], Action] = {}
    for raw in actions:
        action = _parse_action(raw)
        if action is not None:
            result[action.key] = action
    return result


def _collect_journal(path: Path) -> dict[tuple[str, str], Action]:
    """journal 是追加写的 JSONL；同一动作可能出现多次，后写的为准。"""
    result: dict[tuple[str, str], Action] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # 崩溃/磁盘满可能把多字节序列截断，留下非法 UTF-8。按「这份记录
        # 读不出来」处理，让上层按报告过滤时能跳过，而不是让预览/执行 500。
        return result
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            action = _parse_action(json.loads(line))
        except ValueError:
            continue  # 崩溃时可能留下半行，忽略
        if action is not None:
            result[action.key] = action
    return result


def _manifest_paths(path: Path) -> tuple[Path, Path | None]:
    """返回 (快照路径, journal 路径)。接受 .json / .json.journal / 无后缀。"""
    text = str(path)
    if text.endswith(JOURNAL_SUFFIX):
        snapshot = Path(text[: -len(JOURNAL_SUFFIX)])
        return snapshot, path
    return path, Path(text + JOURNAL_SUFFIX)


def load_manifest(path: str | Path) -> ManifestDocument:
    manifest_path = Path(path)
    snapshot_path, journal_path = _manifest_paths(manifest_path)
    if not snapshot_path.is_file() and not (journal_path and journal_path.is_file()):
        raise RestoreError(f"manifest 不存在: {manifest_path}")

    merged: dict[tuple[str, str], Action] = {}
    report: str | None = None
    if snapshot_path.is_file():
        try:
            data = read_json(snapshot_path)
        except (OSError, ValueError) as exc:
            raise RestoreError(f"manifest 无法解析: {exc}") from exc
        merged.update(_collect_snapshot(data))
        if isinstance(data, dict):
            raw_report = data.get("report")
            if isinstance(raw_report, str) and raw_report.strip():
                report = raw_report

    # journal 覆盖快照：崩溃时快照可能停在旧状态，journal 才是最新事实
    if journal_path is not None and journal_path.is_file():
        merged.update(_collect_journal(journal_path))

    # trash 根目录一律由 manifest 文件的实际位置推导，**不信任文件里声明的值**。
    # 否则伪造一份 trash="C:\\" 的 manifest，就能让任意路径通过「dst 必须在
    # trash 内」的校验，把系统文件搬到攻击者指定的位置。
    trash = str(ntpath.dirname(ntpath.abspath(str(snapshot_path))))

    actions = sorted(merged.values(), key=lambda action: (action.group_id, action.src))
    return ManifestDocument(path=snapshot_path, trash=trash, actions=actions, report=report)


def discover_manifests(target: str | Path) -> list[Path]:
    """接受单个 manifest 或一个 trash 目录；目录时按时间倒序返回全部 manifest。

    只写了 journal、快照尚未落盘（apply 中途被强杀）的 manifest 也必须被发现，
    否则「崩溃后还原」这条最重要的保证在传目录时就不成立。
    """
    path = Path(target)
    if path.is_dir():
        found = set(path.glob(MANIFEST_GLOB))
        found.update(
            snapshot for snapshot in (item.with_suffix("") for item in path.glob(MANIFEST_GLOB + JOURNAL_SUFFIX))
        )
        if not found:
            raise RestoreError(f"目录中没有 manifest-*.json: {path}")
        return sorted(found, reverse=True)
    return [path]


# ---------------------------------------------------------------------------
# 路径校验
# ---------------------------------------------------------------------------


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _trash_key(path: str) -> str:
    """隔离区物理路径键：解析 8.3 短名/junction，统一大小写。"""
    try:
        return canonical(path)
    except (OSError, ValueError):
        return _norm(path)


def _is_inside(child: str, parent: str, cache: CanonicalCache | None = None) -> bool:
    """基于规约后的真实路径判断包含关系。

    只用字符串比较不够：trash 内部若有一个指向外部的 junction，字符串上
    仍「在 trash 内」，实际文件却在别处。``canonical`` 会解析 8.3 短名并
    规范化，因此能发现大部分伪装。

    批量预览传入 ``CanonicalCache``：同一隔离区/父目录只解析一次，避免
    每个动作都付 realpath 的成本。
    """
    try:
        if cache is not None:
            child_key = cache.canonical(child)
            parent_key = cache.canonical(parent)
        else:
            child_key = canonical(child)
            parent_key = canonical(parent)
        return ntpath.commonpath([child_key, parent_key]) == parent_key
    except ValueError:
        return False


def _validate_action(
    action: Action, trash: str, *, cache: CanonicalCache | None = None
) -> str | None:
    """还原前校验：源/目标都是本地绝对路径，且 dst 必须位于 trash 内。

    还原会往 ``src`` 写文件，因此 ``src`` 也不能落在系统保护范围内 —— 合法
    manifest 里不会有这种动作（apply 从不移动受保护文件），出现即伪造。
    """
    for label, value in (("src", action.src), ("dst", action.dst)):
        try:
            validate_source_path(value)
        except TrashError as exc:
            return f"{label} 非法：{exc}"
    reason = protected_reason(action.src)
    if reason is not None:
        return f"src 位于受保护路径（{reason}），拒绝写入"
    if not _is_inside(action.dst, trash, cache):
        return "dst 不在该 manifest 的 trash 目录内"
    problem = _recorded_target_problem(action, trash)
    if problem is not None:
        return problem
    if not _mirrors_source(action.src, action.dst, trash):
        return "dst 与 src 不构成隔离区镜像路径（manifest 可能被伪造）"
    # 沿路径检查每一级是否重解析点：字符串在 trash 内、实际经 junction 指向外部
    if _crosses_reparse_point(action.dst, trash):
        return "dst 路径经过符号链接/junction，拒绝还原"
    return None


def _same_path(left: str, right: str) -> bool:
    """路径相等：先按字符串规约比较，失败再用 canonical 兼容 8.3 短名等别名。"""
    if _norm(left) == _norm(right):
        return True
    try:
        return canonical(left) == canonical(right)
    except (OSError, ValueError):
        return False


def _recorded_target_problem(action: Action, trash: str) -> str | None:
    """新格式：按 manifest 记录的 dstBase + conflictIndex 精确重建 dst。

    旧格式（两个字段都没有）返回 None，交给 :func:`_mirrors_source` 走形状
    校验 —— 格式升级不能把已有批次变成无法还原。

    新格式下 ``dst`` 必须**逐字**等于按记录重建的路径，不再接受「形状对但
    序号不同」：隔离区里预先存在的 ``a.dupfind-1.txt`` 不能被一份声称「还原
    ``a.txt``、序号 2」的 manifest 认领。``dstBase`` 本身也必须是 src 的
    镜像路径，否则等于把「合法 base」换成了任意路径。
    """
    if not action.has_conflict_record:
        return None
    if action.dst_base is None or action.conflict_index is None:
        return "manifest 的 dstBase/conflictIndex 记录不完整（manifest 可能被伪造）"
    try:
        letter, relative = relative_to_drive(action.src)
    except TrashError:
        return "src 不是合法的本地绝对路径"
    relative = ntpath.normpath(relative)
    expected_base = ntpath.join(trash, letter, relative)
    if not _same_path(action.dst_base, expected_base):
        return "dstBase 与 src 的隔离区镜像路径不一致（manifest 可能被伪造）"
    if action.conflict_index == 0:
        expected_dst = action.dst_base
    else:
        stem, extension = ntpath.splitext(action.dst_base)
        expected_dst = f"{stem}.dupfind-{action.conflict_index}{extension}"
    if not _same_path(action.dst, expected_dst):
        return "dst 与 manifest 记录的冲突序号不一致（manifest 可能被伪造）"
    return None


def _mirror_relative(letter: str, relative: str, dst: str, trash: str) -> bool:
    try:
        actual = ntpath.relpath(ntpath.normpath(dst), ntpath.normpath(trash))
    except ValueError:
        return False
    parts = [part for part in actual.replace("/", "\\").split("\\") if part]
    if len(parts) < 2 or parts[0].upper() != letter:
        return False
    actual_relative = ntpath.normpath("\\".join(parts[1:]))
    if ntpath.normcase(actual_relative) == ntpath.normcase(relative):
        return True
    # 同名冲突时 apply 只改最后一段文件名：<stem>.dupfind-<n><ext>。
    # 无扩展名文件（LICENSE -> LICENSE.dupfind-1）的 splitext 会把
    # ".dupfind-1" 当成扩展名，所以不能用 actual 的 splitext 反推。
    if ntpath.normcase(ntpath.dirname(actual_relative)) != ntpath.normcase(ntpath.dirname(relative)):
        return False
    stem, extension = ntpath.splitext(ntpath.basename(relative))
    prefix = ntpath.normcase(f"{stem}.dupfind-")
    suffix = ntpath.normcase(extension)
    actual_name = ntpath.normcase(ntpath.basename(actual_relative))
    if not actual_name.startswith(prefix):
        return False
    rest = actual_name[len(prefix) :]
    if suffix:
        if not rest.endswith(suffix):
            return False
        rest = rest[: -len(suffix)]
    return rest.isdigit()


def _mirrors_source(src: str, dst: str, trash: str) -> bool:
    """dst 必须等于 ``<trash>\\<盘符>\\<src 相对路径>``（允许 ``.dupfind-N``）。

    apply 的 ``TrashManager.target_for`` 只会生成这个形状。只校验「dst 在
    trash 内」是不够的：一份伪造 manifest 可以把隔离区里其他批次/其他报告
    的唯一副本写成某动作的 dst，再借「还原」把它搬到任意合法 src 上。

    字符串比较成功时不走 canonical（上万文件时 realpath 太慢）；只有失败
    才用 canonical 重试，兼容 8.3 短名等字符串别名。junction 是否放行仍由
    ``_crosses_reparse_point`` 按真实路径判断，不由这里决定。
    """
    try:
        letter, relative = relative_to_drive(src)
    except TrashError:
        return False
    relative = ntpath.normpath(relative)
    if _mirror_relative(letter, relative, dst, trash):
        return True
    try:
        return _mirror_relative(letter, relative, canonical(dst), canonical(trash))
    except (OSError, ValueError):
        return False


def validate_action(
    action: Action, trash: str, *, cache: CanonicalCache | None = None
) -> str | None:
    """公开的只读校验：Web 预览与真实执行必须共用同一套安全判定。"""
    return _validate_action(action, trash, cache=cache)


def _crosses_reparse_point(path: str, root: str) -> bool:
    """检查 root 到 path 之间是否有重解析点（junction/符号链接）。"""
    try:
        relative = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:
        return False
    if relative.startswith(".."):
        return True
    current = os.path.abspath(root)
    for part in relative.split(os.sep):
        current = os.path.join(current, part)
        if os.path.lexists(current) and _is_reparse_point(current):
            return True
    return False


def _conflict_target(src: str) -> str:
    """目标已存在时，生成一个不冲突的还原路径。"""
    stem, extension = ntpath.splitext(src)
    counter = 1
    candidate = f"{stem}.restored-{counter}{extension}"
    while os.path.exists(long_path(candidate)):
        counter += 1
        candidate = f"{stem}.restored-{counter}{extension}"
    return candidate


def _move_back(src: str, dst: str, *, replace: bool = False) -> bool:
    """把 dst 移回 src；``replace`` 时覆盖已存在的 src。

    任何失败都返回 False 而不是抛异常 —— 一条动作失败不应该中断整批还原
    （原盘符可能已拔掉、原目录可能已无权限）。
    """
    try:
        os.makedirs(long_path(ntpath.dirname(src)), exist_ok=True)
    except OSError:
        return False
    if not replace:
        # 不能用 shutil.move：Windows 上目标已存在时它内部会从 os.rename
        # 回退到 copy2+unlink，仍然覆盖目标（实测）。同卷先用 os.rename
        # （目标存在必失败），跨卷再用不带 REPLACE_EXISTING 的 MoveFileEx。
        try:
            os.rename(long_path(dst), long_path(src))
            return True
        except OSError:
            return move_file_no_replace(dst, src)
    # 覆盖场景是用户显式选择 overwrite（仅 CLI），才允许 REPLACE_EXISTING。
    return move_file(dst, src)


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------


def _absolute_report_key(value: str | None) -> str | None:
    """把报告路径规约成可比较的绝对路径；相对路径一律返回 None。

    旧版 manifest 的 report 可能是相对路径（d70aed0 之前 apply 原样保存
    ``document.path``）。不能用 ``os.path.abspath`` 按当前进程 CWD 猜 ——
    当时的 CWD 已经不可知，猜中同名文件会把这批「无法归属」的记录当成
    目标报告的批次还原。
    """
    if not value:
        return None
    text = value.replace("/", "\\")
    drive, _ = ntpath.splitdrive(text)
    if not ntpath.isabs(text) or not drive:
        return None
    try:
        return _norm(text)
    except (OSError, ValueError):
        return None


def _manifest_matches_report(document: ManifestDocument, report: str) -> bool:
    """manifest 的 report 字段是否指向这次要还原的报告（只接受绝对路径）。"""
    left = _absolute_report_key(document.report)
    right = _absolute_report_key(report)
    return left is not None and right is not None and left == right


def run_restore(
    target: str | Path, options: RestoreOptions, stats: RestoreStats | None = None
) -> int:
    if options.on_conflict not in CONFLICT_MODES:
        raise RestoreError(f"--on-conflict 必须是 {', '.join(CONFLICT_MODES)} 之一")

    stats = stats if stats is not None else RestoreStats()
    # 用户显式指定单个 manifest 文件时，它读不出来就是参数/记录错误；
    # 不能当成「其他报告批次」静默跳过，否则 CLI 会把损坏误报成「没事可做」。
    target_is_dir = Path(target).is_dir()
    documents: list[ManifestDocument] = []
    for path in discover_manifests(target):
        try:
            documents.append(load_manifest(path))
        except RestoreError:
            # 按报告还原目录时，一份损坏的其他批次不应挡住宿主批次；整区
            # 还原保持原语义：任何一份读不出来都在移动任何文件之前中止。
            if options.report is None or not target_is_dir:
                raise
            stats.unreadable_manifests += 1
            say(f"\nmanifest: {path}\n  跳过：无法读取。")
    touched: dict[str, str] = {}

    say(f"模式: {'dry-run（不移动）' if options.dry_run else '实际还原'}")
    for document in documents:
        if options.report is not None and not _manifest_matches_report(document, options.report):
            stats.filtered_manifests += 1
            say(f"\nmanifest: {document.path}")
            say("  跳过：report 与本次还原范围不匹配。")
            continue
        say(f"\nmanifest: {document.path}")
        say(f"trash:    {document.trash}")
        restorable = document.restorable
        # group 过滤只缩小「这次遍历哪些动作」，document.actions 保持完整：
        # _persist 会把它整份写回，未选中的动作必须原样保留。
        pending = [
            action
            for action in restorable
            if options.group_ids is None or action.group_id in options.group_ids
        ]
        stats.filtered_actions += len(restorable) - len(pending)
        if not pending:
            say("  没有待还原的动作。")
            continue

        changed = False
        for action in pending:
            outcome = _restore_one(action, document.trash, options, stats)
            if outcome == "restored":
                if not options.dry_run:
                    action.status = "restored"
                    action.error = None
                    changed = True
            elif outcome == "skipped":
                pass

        if changed:
            # 写回失败时不能同步状态：manifest 仍是 completed，同步会把刚
            # 还原的组重新标成已处置，下一次打开报告又是错的
            if not _persist(document):
                stats.persist_failures += 1
                stats.state_synced = False
                say("  [警告] manifest 写回失败，处置状态无法同步")
            else:
                report_key = _absolute_report_key(document.report)
                if report_key is not None:
                    touched[report_key] = document.trash
                elif document.report:
                    # 有来源但无法可靠解析（旧版相对路径）：状态不能同步，
                    # 必须让调用方知道页面可能仍显示「已处置」。
                    stats.state_synced = False
                    say("  [警告] manifest 的 report 不是绝对路径，无法同步处置状态")

    if touched and stats.unreadable_manifests:
        # 有 manifest 读不出来时，sync 重扫同样看不到它们，会把这些组当成
        # 「没有 completed 动作」从状态里删掉，而文件仍在隔离区。宁可不更新
        # 状态并明确告警。
        stats.state_synced = False
        say("  [警告] 有 manifest 无法读取，跳过状态同步以免误删处置记录")
    elif touched:
        # 还原后这些组必须回到「待处理」，否则页面还说它们已处置，用户
        # 既不能再勾选、也看不到文件其实已经回来了。
        from .report_state import sync_after_restore

        for report_path, trash_dir in touched.items():
            if not sync_after_restore(report_path, trash_dir):
                stats.state_synced = False
                stats.sync_errors.append(report_path)
                say(f"  [警告] 无法同步处置状态: {report_path}")

    say()
    prefix = "（dry-run：未移动任何文件）" if options.dry_run else ""
    say(
        f"完成：还原 {stats.restored} 个文件，{format_size(stats.restored_bytes)}；"
        f"跳过 {stats.skipped}，缺失 {stats.missing}，失败 {stats.failed} {prefix}".rstrip()
    )
    if stats.already_restored:
        say(f"其中 {stats.already_restored} 个文件原位置已存在（此前已经还原）")
    if stats.filtered_manifests or stats.filtered_actions:
        say(
            f"过滤：{stats.filtered_manifests} 份 manifest、{stats.filtered_actions} 个动作"
            "不在本次还原范围。"
        )
    if stats.unreadable_manifests:
        say(f"警告：{stats.unreadable_manifests} 份 manifest 无法读取，已跳过。")
    # 退出码要能区分「失败」与「没事可做」，否则脚本无法判断
    if stats.failed:
        return 2
    return 0 if stats.restored else 1


def _restore_one(action: Action, trash: str, options: RestoreOptions, stats: RestoreStats) -> str:
    problem = _validate_action(action, trash)
    if problem is not None:
        stats.failed += 1
        say(f"  [拒绝] {action.src} —— {problem}")
        return "failed"

    src_exists = os.path.exists(long_path(action.src))
    dst_exists = os.path.exists(long_path(action.dst))
    if src_exists and dst_exists and os.path.samefile(long_path(action.src), long_path(action.dst)):
        # 同一物理文件（硬链接或已还原），无需移动。completed 时仍要落盘
        # restored 并触发状态同步，否则该组会永远停在「已处置」。
        if action.status == "completed":
            stats.restored += 1
            stats.restored_bytes += action.size
            stats.already_restored += 1
            say(f"  [已在原处] {action.src}")
            return "restored"
        stats.skipped += 1
        say(f"  [已是同一文件] {action.src}")
        return "skipped"

    # 幂等：原位置已有文件、隔离区已无文件。
    if src_exists and not dst_exists:
        if action.status == "completed":
            # 上一次确实移动过（completed），但可能在写快照前崩溃 —— 必须
            # 按 restored 处理并落盘。只当 skipped 的话 manifest 会永远停在
            # completed，状态文件也就永远显示「已处置」，无法恢复为待处理。
            stats.restored += 1
            stats.restored_bytes += action.size
            stats.already_restored += 1
            say(f"  [已还原] {action.src}")
            return "restored"
        # pending：只是登记了、移动根本没发生，没有可还原的动作
        stats.skipped += 1
        say(f"  [未移动] {action.src}（登记后没有移动，无需还原）")
        return "skipped"
    if not dst_exists:
        stats.missing += 1
        say(f"  [缺失] {action.dst} 不存在，跳过")
        return "missing"

    target = action.src
    replace = False
    conflict_rename = False
    if src_exists:
        if options.on_conflict == "skip":
            stats.skipped += 1
            say(f"  [冲突] {action.src} 已存在，跳过（可用 --on-conflict rename 另存）")
            return "skipped"
        if options.on_conflict == "rename":
            target = _conflict_target(action.src)
            conflict_rename = True
        else:  # overwrite
            replace = True

    # dry-run 必须在任何写操作之前返回 —— 否则 overwrite 会真的删掉文件
    if options.dry_run:
        verb = "覆盖并还原" if replace else "还原"
        say(f"  [DRY-RUN] {verb} {action.dst} -> {target}")
        stats.restored += 1
        stats.restored_bytes += action.size
        return "restored"

    moved = _move_back(target, action.dst, replace=replace)
    if not moved and conflict_rename:
        # 探测与 rename 之间目标可能被抢建；no-replace 失败后改名重试。
        # 只对「本来就在改名避让」的路径重试，普通失败换名字也不会成功。
        for _ in range(5):
            target = _conflict_target(action.src)
            if _move_back(target, action.dst, replace=False):
                moved = True
                break
    if not moved:
        stats.failed += 1
        say(f"  [失败] {action.dst} -> {target}")
        return "failed"
    stats.restored += 1
    stats.restored_bytes += action.size
    say(f"  [还原] {action.dst} -> {target}")
    return "restored"


def _action_payload(action: Action) -> dict[str, object]:
    """写回快照的动作行；新格式字段必须原样保留，否则下次校验会退化。"""
    row: dict[str, object] = {
        "groupId": action.group_id,
        "src": action.src,
        "dst": action.dst,
        "size": action.size,
        "status": action.status,
        "error": action.error,
    }
    if action.dst_base is not None:
        row["dstBase"] = action.dst_base
    if action.conflict_index is not None:
        row["conflictIndex"] = action.conflict_index
    return row


def _persist(document: ManifestDocument) -> bool:
    """把已还原的动作写回快照，使重复执行时自动跳过；返回是否成功。"""
    payload: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "createdAt": iso_now(),
        "report": None,
    }
    # 保留原有字段（createdAt / report），不要因为写回状态就把来源信息抹掉
    try:
        existing = read_json(document.path)
        if isinstance(existing, dict):
            payload.update(existing)
    except (OSError, ValueError):
        pass
    payload["version"] = MANIFEST_VERSION
    payload["restoredAt"] = iso_now()
    payload["trash"] = document.trash
    if document.report:
        payload["report"] = document.report
    payload["actions"] = [_action_payload(action) for action in document.actions]
    try:
        write_json_atomic(document.path, payload)
    except OSError as exc:
        say(f"  [警告] 无法写回 manifest：{exc}")
        return False
    # journal 里的旧状态会覆盖刚写回的快照（load_manifest 中 journal 优先），
    # 不删掉的话下次执行看到的仍是 completed，写回等于白做。
    journal = Path(str(document.path) + JOURNAL_SUFFIX)
    try:
        journal.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        say(f"  [警告] 无法清理 journal：{exc}（下次仍可能显示为未还原）")
        return False
    return True


# ---------------------------------------------------------------------------
# empty
# ---------------------------------------------------------------------------


def _validate_trash(trash: str) -> str:
    """校验清空目标：必须是本地绝对路径、不是盘符根目录、也不在系统保护范围内。

    ``empty`` 是不可逆操作，这里必须比 ``apply`` 更严格 —— 用户完全可能手滑
    写成 ``dupfind empty C:\\Windows``。
    """
    text = str(trash or "").strip().replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        raise RestoreError(f"trash 必须是本地盘符路径: {trash}")
    if text.startswith("\\\\?\\"):
        text = text[len("\\\\?\\") :]
    if not ntpath.isabs(text):
        raise RestoreError(f"trash 必须是本地绝对路径: {trash}")
    if text.startswith("\\\\"):
        raise RestoreError(f"trash 必须是本地盘符路径（不接受 UNC 共享）: {trash}")
    resolved = canonical(text)
    drive, rest = ntpath.splitdrive(resolved)
    if not drive:
        raise RestoreError(f"trash 必须是本地绝对路径: {trash}")
    parts = [part for part in rest.replace("/", "\\").split("\\") if part]
    if not parts:
        raise RestoreError(f"拒绝清空盘符根目录: {trash}")
    reason = protected_reason(trash)
    if reason is not None:
        raise RestoreError(f"拒绝清空受保护目录: {trash}（{reason}）")
    # 根目录本身是 junction/符号链接时，os.walk 会顺着它删到别处去。
    # 真实隔离区是 dupfind 自己建的普通目录，不会出现这种情况。
    if _is_reparse_point(text):
        raise RestoreError(f"拒绝清空符号链接/junction: {trash}")
    return os.path.abspath(text)


def _collect_trash(root: str) -> tuple[list[Path], list[Path], int]:
    """枚举隔离区里的 payload 与 manifest。

    手工递归而不用 ``os.walk``，原因有两条：

    * ``os.walk`` 在 Windows 上会跟随 junction（Python 3.11 实测），
      指向隔离区之外的目录会被一起遍历甚至删除；
    * ``os.walk`` 传入的根路径没有 ``\\\\?\\`` 前缀，镜像目录一旦超过 260
      字符，深层的文件根本列不出来 —— 隔离区看起来「清空完成」，文件却还在。

    manifest 只认 trash 根目录下、dupfind 自己命名的文件；嵌套的「manifest-」
    文件是用户数据，不能当成还原记录，也不能拿它当「这是隔离区」的证据。
    """
    files: list[Path] = []
    manifests: list[Path] = []
    skipped_links = 0

    def visit(current: str) -> None:
        nonlocal skipped_links
        try:
            with os.scandir(long_path(current)) as iterator:
                entries = list(iterator)
        except OSError:
            return
        at_root = _same_dir(current, root)
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_dir(follow_symlinks=False):
                    is_dir = True
                else:
                    is_dir = False
            except OSError:
                continue
            if _is_reparse_point(entry.path):
                skipped_links += 1
                continue
            if is_dir:
                visit(entry.path)
                continue
            # NTFS 大小写不敏感：改名后的标记也必须认出来，否则会被当 payload 删掉。
            if at_root and os.path.normcase(path.name) == os.path.normcase(TRASH_MARKER_NAME):
                # 标记不是 payload；删掉后目录就不再被识别为隔离区。
                continue
            if at_root and (
                _MANIFEST_NAME.match(path.name)
                or (
                    _is_journal_name(path.name)
                    and _MANIFEST_NAME.match(path.name[: -len(JOURNAL_SUFFIX)])
                )
            ):
                # journal 与快照是同一份记录，必须一起保留或一起删除：
                # 漏掉 journal 会让崩溃后的最新动作被当成普通 payload 删掉，
                # 保留下来的空快照又让 restore 以为「没有可还原的动作」。
                manifests.append(Path(strip_long_prefix(entry.path)))
                continue
            files.append(Path(strip_long_prefix(entry.path)))

    visit(root)
    return files, manifests, skipped_links


def _empty_file_metrics(
    path: Path,
) -> tuple[int, int, int | None, tuple[object, ...] | None] | None:
    """返回 (逻辑大小, 硬链接数, 实际占用或 None, 物理文件身份或 None)。"""
    try:
        info = os.stat(long_path(str(path)), follow_symlinks=False)
    except OSError:
        return None
    identity: tuple[object, ...] | None = None
    try:
        ino = int(getattr(info, "st_ino", 0) or 0)
        dev = int(getattr(info, "st_dev", 0) or 0)
        if ino:
            identity = ("stat", dev, ino)
    except (TypeError, ValueError):
        identity = None
    if identity is None:
        # os.stat 可能不给 FileId，退回 Win32；来源打标签避免键相撞。
        fallback = file_identity(str(path))
        if fallback is not None:
            identity = ("win32", fallback[0], fallback[1])
    allocated = allocated_size(str(path))
    return int(info.st_size), int(info.st_nlink), allocated, identity


def _links_closed(record: dict[str, Any]) -> bool:
    """该物理文件在隔离区内的所有硬链接是否都在本次删除范围内。"""
    identity = record.get("identity")
    nlink = int(record.get("nlink") or 0)
    paths = record.get("paths") or []
    if identity is not None:
        return nlink == len(paths)
    # 拿不到 FileId 时只能按单链接判断；nlink>1 一律视为可能仍有外部链接。
    return nlink == 1


#: 一次 inspect 最多枚举多少个 payload 文件。超过即 ``truncated``，预览仍可看，
#: 但不允许签发还原令牌或清空 —— 未枚举到的文件同样会被 empty 删除。
MAX_INSPECT_FILES = 200_000


def _stat_batch(path: Path) -> tuple[int, int] | None:
    """(字节数, mtime_ns)；快照与 journal 合并时取和与较新值。"""
    try:
        info = os.stat(long_path(str(path)), follow_symlinks=False)
    except OSError:
        return None
    return int(info.st_size), int(info.st_mtime_ns)


def _logical_batches(manifests: list[Path]) -> list[TrashBatch]:
    """把快照与 journal 合并成逻辑批次，一行一批。

    journal 是崩溃恢复的权威动作来源：只写了 journal、快照还没落盘的批次
    也必须出现（``journal_only=True``），否则崩溃后用户既看不到这批文件，
    也无从还原。
    """
    snapshots: dict[str, tuple[int, int]] = {}
    journals: dict[str, tuple[int, int]] = {}
    for path in manifests:
        text = str(path)
        if _is_journal_name(path.name):
            key = ntpath.normcase(ntpath.abspath(text[: -len(JOURNAL_SUFFIX)]))
            target = journals
        else:
            key = ntpath.normcase(ntpath.abspath(text))
            target = snapshots
        stat = _stat_batch(path)
        if stat is not None:
            target[key] = stat

    batches: list[TrashBatch] = []
    for key in sorted(set(snapshots) | set(journals)):
        snapshot = snapshots.get(key)
        journal = journals.get(key)
        size = (snapshot[0] if snapshot else 0) + (journal[0] if journal else 0)
        mtimes = [item[1] for item in (snapshot, journal) if item is not None]
        if not mtimes:
            continue
        batches.append(
            TrashBatch(
                path=key,
                size=size,
                mtime_ns=max(mtimes),
                journal_only=snapshot is None,
            )
        )
    batches.sort(key=lambda batch: (batch.mtime_ns, batch.path))
    return batches


def inspect_trash(
    trash: str | Path,
    *,
    max_files: int | None = None,
) -> TrashInspection:
    """统一枚举隔离区：payload、manifest、逻辑批次与物理文件聚合。

    预览、清空、还原与指纹都从这里派生，保证口径一致。``truncated`` 为真时
    调用方**必须**拒绝签发还原令牌或执行清空。

    ``keep_manifests`` 不属于枚举结果：它只进指纹标志，必须由调用方在
    ``trash_fingerprint(..., keep_manifests=...)`` 时显式传入，否则
    「预览说保留 manifest、执行却删掉」这类两端口径不一致会逃过 same_as。
    """
    root = _validate_trash(str(trash))
    if not os.path.isdir(long_path(root)):
        raise RestoreError(f"隔离区不存在: {root}")
    limit = MAX_INSPECT_FILES if max_files is None else int(max_files)
    files, manifests, skipped_links = _collect_trash(root)
    truncated = len(files) > limit
    if truncated:
        files = files[:limit]
    # 没有 manifest 也没有 marker 的目录不是隔离区：多半是把资料目录写错了，
    # empty 是不可逆的，必须拒绝而不是照删。
    if not manifests and not os.path.exists(long_path(trash_marker_path(root))):
        raise RestoreError(
            f"目录根下没有 dupfind 的 manifest-<时间戳>.json，看起来不是隔离区，拒绝处理: {root}"
        )
    _check_trash_identity(root, manifests)

    groups: dict[object, dict[str, Any]] = {}
    unmeasured = 0
    for path in files:
        meta = _empty_file_metrics(path)
        if meta is None:
            # 仍会被删除，但计不进任何字节口径；不计数会静默漏掉它。
            unmeasured += 1
            continue
        size, nlink, allocated, identity = meta
        key: object = identity if identity is not None else ("path", _norm(str(path)))
        record = groups.get(key)
        if record is None:
            groups[key] = {
                "paths": [path],
                "size": size,
                "nlink": nlink,
                "allocated": allocated if allocated is not None else size,
                "unknown": allocated is None,
                "identity": identity,
            }
            continue
        paths = record["paths"]
        assert isinstance(paths, list)
        paths.append(path)
        if allocated is not None and record["unknown"]:
            record["allocated"] = allocated
            record["unknown"] = False

    batches = _logical_batches(manifests)
    for batch in batches:
        try:
            document = load_manifest(batch.path)
        except (RestoreError, OSError, ValueError):
            continue
        batch.actions = len(document.actions)
        batch.report = document.report

    return TrashInspection(
        root=root,
        payload=files,
        manifests=manifests,
        batches=batches,
        skipped_links=skipped_links,
        truncated=truncated,
        groups=groups,
        unmeasured=unmeasured,
    )


def trash_fingerprint(
    inspection: TrashInspection,
    *,
    keep_manifests: bool = True,
    marker_sha256: str | None = None,
) -> TrashFingerprint:
    """从 inspect 结果构造契约指纹；marker 缺失/不可读时 ``trash_invalid``。

    ``truncated`` 会原样进入指纹：契约规定截断的指纹 ``same_as`` 恒为 false、
    ``RestoreToken`` 拒绝构造，因此调用方据此拒绝执行。展示层仍可拿到它，
    用来告诉用户「隔离区很大，请用 CLI」。

    ``marker_sha256`` 由调用方传入时直接使用（例如已读过一次 marker），否则
    读取原始字节计算 —— 契约要求对原始字节做 SHA-256，不解析、不重排。
    """
    if marker_sha256 is None:
        marker_path = trash_marker_path(inspection.root)
        try:
            with open(long_path(marker_path), "rb") as handle:
                marker_sha256 = sha256_digest(handle.read())
        except FileNotFoundError as exc:
            raise RestoreError(
                "隔离区缺少身份标记，请先运行 dupfind empty <隔离区> --adopt 认领: "
                f"{marker_path}"
            ) from exc
        except OSError as exc:
            raise RestoreError(f"隔离区身份标记无法读取: {marker_path}") from exc
    # 物理身份按路径反查 inspect 已聚合的簇：同一硬链接簇的多条路径必须得到
    # 同一个 identity，否则指纹会把它们算成不同物理文件。
    identity_by_path = {
        str(path): record["identity"]
        for record in inspection.groups.values()
        for path in record["paths"]
    }
    payload: list[PayloadEntry] = []
    for path in inspection.payload:
        try:
            info = os.stat(long_path(str(path)), follow_symlinks=False)
        except OSError as exc:
            raise RestoreError(f"payload 无法读取: {path}") from exc
        identity = identity_by_path.get(str(path))
        payload.append(
            PayloadEntry(
                relpath=_payload_relpath(path, inspection.root),
                size=int(info.st_size),
                mtime_ns=int(info.st_mtime_ns),
                nlink=max(1, int(info.st_nlink)),
                identity=":".join(str(part) for part in identity)
                if identity is not None
                else ntpath.normcase(ntpath.abspath(str(path))),
            )
        )
    manifests = [
        ManifestEntry(path=batch.path, size=batch.size, mtime_ns=batch.mtime_ns)
        for batch in inspection.batches
    ]
    return TrashFingerprint.create(
        path=inspection.root,
        payload=payload,
        manifests=manifests,
        marker_sha256=marker_sha256,
        allocated_bytes=inspection.allocated_bytes,
        skipped_links=inspection.skipped_links,
        keep_manifests=keep_manifests,
        truncated=inspection.truncated,
    )


def _payload_relpath(path: Path, root: str) -> str:
    try:
        relative = ntpath.relpath(ntpath.abspath(str(path)), ntpath.abspath(root))
    except ValueError as exc:
        raise RestoreError(f"payload 路径无法相对隔离区: {path}") from exc
    return relative.replace("/", "\\")



def _check_trash_identity(root: str, manifests: list[Path]) -> None:
    """确认 ``root`` 真的是 dupfind 隔离区，而不是「根下恰好有个同名文件」。

    优先级：marker > 有效旧 manifest（版本 + trash 字段与目录一致）> journal
    里的合法动作。全部不满足时拒绝，绝不按文件名猜测。
    """
    marker_path = trash_marker_path(root)
    if os.path.exists(long_path(marker_path)):
        try:
            marker = read_trash_marker(root)
        except TrashError as exc:
            raise RestoreError(str(exc)) from exc
        if marker is None or marker.get("version") != TRASH_MARKER_VERSION:
            raise RestoreError(f"隔离区标记无效，拒绝清空: {marker_path}")
        declared = marker.get("trash")
        if not isinstance(declared, str) or _trash_key(declared) != _trash_key(root):
            raise RestoreError(f"隔离区标记指向另一个目录，拒绝清空: {marker_path}")
        return

    for path in manifests:
        if _is_journal_name(path.name):
            continue
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION:
            continue
        declared = data.get("trash")
        if not isinstance(declared, str) or not declared.strip():
            continue
        # 相对路径会按 CWD 解析，必须要求本地绝对路径。
        try:
            validate_source_path(declared)
        except TrashError:
            continue
        if _trash_key(declared) == _trash_key(root):
            return

    # 崩溃时可能只有 journal、没有快照；至少要求一条动作的 dst 落在本目录内，
    # 且 src 是本地绝对路径。
    for path in manifests:
        if not _is_journal_name(path.name):
            continue
        try:
            # 流式逐行读：崩溃留下的 journal 可能有几十万行，不能整份读进内存。
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        action = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(action, dict):
                        continue
                    dst, src = action.get("dst"), action.get("src")
                    if not isinstance(dst, str) or not isinstance(src, str):
                        continue
                    try:
                        validate_source_path(src)
                        validate_source_path(dst)
                    except TrashError:
                        continue
                    if _is_inside(dst, root):
                        return
        except OSError:
            continue

    raise RestoreError(
        f"目录根下有 manifest-*.json，但没有一份是有效的 dupfind 隔离区记录，拒绝清空: {root}"
    )


def adopt_trash(trash: str | Path) -> str:
    """给旧版隔离区补写身份标记；只认领，不删除任何文件。

    识别规则与 ``empty`` 一致：已有合法 marker 直接返回；没有 marker 时
    必须能由旧 manifest/journal 证明身份，否则拒绝。给任意资料目录补
    marker 等于把它认定为可被清空的隔离区，不能靠文件名猜测。

    调用方（CLI）负责持有隔离区锁；直接调用本函数的代码也应自行保证互斥。
    """
    root = _validate_trash(trash)
    if not os.path.isdir(long_path(root)):
        raise RestoreError(f"隔离区目录不存在: {root}")
    marker_path = trash_marker_path(root)
    if os.path.exists(long_path(marker_path)):
        try:
            marker = read_trash_marker(root)
        except TrashError as exc:
            raise RestoreError(str(exc)) from exc
        declared = marker.get("trash") if marker is not None else None
        if not isinstance(declared, str) or _trash_key(declared) != _trash_key(root):
            raise RestoreError(f"隔离区标记指向另一个目录，拒绝认领: {marker_path}")
        return marker_path

    try:
        manifests = discover_manifests(root)
    except RestoreError as exc:
        raise RestoreError(f"目录里没有可识别的 dupfind manifest，拒绝认领: {root}") from exc
    _check_trash_identity(root, manifests)
    try:
        write_trash_marker(root)
    except OSError as exc:
        raise RestoreError(f"无法写入隔离区标记 {marker_path}: {exc}") from exc
    # 写后复核：并发场景下另一个进程可能刚创建了指向别处的 marker。
    try:
        marker = read_trash_marker(root)
    except TrashError as exc:
        raise RestoreError(str(exc)) from exc
    declared = marker.get("trash") if marker is not None else None
    if not isinstance(declared, str) or _trash_key(declared) != _trash_key(root):
        raise RestoreError(f"隔离区标记指向另一个目录，拒绝认领: {marker_path}")
    return marker_path


def run_empty(trash: str, options: EmptyOptions, stats: EmptyStats | None = None) -> int:
    root = _validate_trash(trash)
    if not os.path.isdir(long_path(root)):
        say(f"trash 目录不存在：{root}")
        return 1

    stats = stats if stats is not None else EmptyStats()
    # 预览与执行共用同一个枚举：预览数字小于实际删除，比没有预览更危险。
    inspection = inspect_trash(root)
    if inspection.truncated:
        # 截断的枚举不能用来清空：未枚举到的文件同样会被删除，而用户看到的
        # 数字小于实际，等于给了虚假的「只有这么多」。
        raise RestoreError(
            f"隔离区文件数超过 {MAX_INSPECT_FILES}，无法安全清空；请先用 CLI 分批处理: {root}"
        )
    files = inspection.payload
    manifests = inspection.manifests
    skipped_links = inspection.skipped_links
    groups = inspection.groups
    # manifests 里还混着 .json.journal（与快照同生共死），计数时只算逻辑批次
    snapshot_count = inspection.manifest_count
    if options.keep_manifests:
        stats.kept_manifests = snapshot_count
    if skipped_links:
        say(f"跳过 {skipped_links} 个符号链接/junction（不跟随，避免越界删除）")

    stats.scanned_files = len(files)
    stats.scanned_logical_bytes = inspection.logical_bytes
    stats.scanned_allocated_bytes = inspection.allocated_bytes
    stats.reclaimable_bytes = inspection.reclaimable_bytes
    stats.allocated_unknown_files = inspection.unmeasured + sum(
        1 for record in groups.values() if record["unknown"]
    )

    say(f"trash: {root}")
    say(f"模式: {'dry-run（不删除）' if options.dry_run else '实际删除'}")
    say(
        f"待删除 {len(files)} 个文件，实际占用 {format_size(stats.scanned_allocated_bytes)}"
        f"（预计可释放 {format_size(stats.reclaimable_bytes)}）"
    )
    if manifests:
        if options.keep_manifests:
            say(f"保留 {snapshot_count} 个 manifest（还原记录；用 --purge-manifests 一并删除）")
        else:
            say(f"另有 {snapshot_count} 个 manifest 将一并删除")

    if not files and not (manifests and not options.keep_manifests):
        # 没有 payload 可删时仍然清理空目录：restore 之后镜像目录会留下空壳
        # （trash\C\Users\...），不清掉的话隔离区看起来还是一堆东西。
        if not options.dry_run:
            _prune_empty_dirs(root)
        say("没有可删除的文件。")
        return 0

    if options.dry_run:
        for path in files[:20]:
            say(f"  [DRY-RUN] 删除 {path}")
        if len(files) > 20:
            say(f"  …… 另有 {len(files) - 20} 个文件")
        if not options.keep_manifests:
            for path in manifests:
                say(f"  [DRY-RUN] 删除 {path}")
        say("\n（dry-run：未删除任何文件，加 --no-dry-run 执行）")
        return 0

    deleted: set[Path] = set()
    for path in files:
        try:
            # 不能直接用 os.unlink：隔离区里的文件常带只读位（微信/QQ 收的文件、
            # 安装包），Windows 上对只读文件 unlink 一律 WinError 5，
            # 「清空隔离区」就会永远失败。remove_file 会先清掉只读属性。
            remove_file(str(path))
            stats.removed_files += 1
            deleted.add(path)
        except OSError as exc:
            stats.failed += 1
            say(f"  [失败] {path} —— {exc}")

    # 所有链接都删掉才算移出隔离区；全卷链接归零才算真正释放。
    # 逻辑大小单列，不拿 st_size 之和冒充「实际释放」。
    for record in groups.values():
        paths = record["paths"]
        assert isinstance(paths, list)
        if not all(path in deleted for path in paths):
            continue
        stats.removed_logical_bytes += int(record["size"])
        stats.removed_allocated_bytes += int(record["allocated"])
        if _links_closed(record):
            if not record["unknown"]:
                stats.removed_bytes += int(record["allocated"])
        else:
            stats.shared_files += 1
            stats.shared_bytes += int(record["allocated"])

    # 顺序要紧：先删 payload 再删 manifest。否则 journal 的目录先被清空，
    # 后面删除 manifest 失败时，还原记录就丢了。
    if not options.keep_manifests:
        if stats.failed:
            # 有 payload 删不掉时，它的还原记录还有用，不能一并清掉
            say(f"  有 {stats.failed} 个文件删除失败，保留全部 manifest 以便还原")
        else:
            for path in manifests:
                try:
                    remove_file(str(path))
                except OSError as exc:
                    stats.failed += 1
                    say(f"  [失败] {path} —— {exc}")

    _prune_empty_dirs(root)

    say(
        f"\n完成：删除 {stats.removed_files} 个文件，实际释放 {format_size(stats.removed_bytes)}；"
        f"失败 {stats.failed}"
    )
    if stats.removed_allocated_bytes != stats.removed_bytes:
        say(
            f"  删除文件占用合计 {format_size(stats.removed_allocated_bytes)}，"
            f"原始大小 {format_size(stats.removed_logical_bytes)}"
        )
    if stats.shared_files:
        say(
            f"  其中 {stats.shared_files} 个文件的硬链接仍留在隔离区外，"
            f"未真正释放 {format_size(stats.shared_bytes)}"
        )
    if stats.allocated_unknown_files:
        say(f"  {stats.allocated_unknown_files} 个文件无法确认实际占用，未计入实际释放")
    return 2 if stats.failed else 0


def _is_reparse_point(path: str) -> bool:
    """判断是否符号链接/junction；失败时保守地当作是（宁可不删）。"""
    try:
        info = os.lstat(long_path(path))
    except OSError:
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    # 没有 st_file_attributes 时退回 st_reparse_tag / 链接计数判断
    return getattr(info, "st_reparse_tag", 0) != 0


def _prune_empty_dirs(root: str) -> None:
    """自底向上删除空目录；只删真正空的目录，因此保留 manifest 的目录自然留下。

    不能直接用 ``os.walk``：它在 Windows 上会跟随 junction，随后对
    ``trash\\link\\sub`` 调用 ``os.rmdir`` 删掉的是链接指向的**外部真实目录**
    （实测：junction 指向的目录里的空子目录会被删掉）。这里手工递归，遇到
    重解析点既不进入也不删除。
    """
    order: list[str] = []

    def collect(current: str) -> None:
        try:
            with os.scandir(long_path(current)) as iterator:
                entries = list(iterator)
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if _is_reparse_point(entry.path):
                continue
            collect(entry.path)
        order.append(current)

    collect(root)
    for current in order:
        # scandir 返回的路径带 \\?\ 前缀，直接和 root 比字符串永远不相等，
        # 会把 trash 根目录也删掉
        if _same_dir(current, root):
            continue
        try:
            if not os.listdir(long_path(current)):
                os.rmdir(long_path(current))
        except OSError:
            pass


def _same_dir(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        return os.path.normcase(os.path.normpath(strip_long_prefix(value)))

    return norm(left) == norm(right)
