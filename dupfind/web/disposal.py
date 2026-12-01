"""Web 处置闭环：预览、执行、还原、清空。

这一层只做三件事，全部复用 CLI 已有的逻辑：

* :func:`build_preview` —— 把报告算成「会移动哪些文件、释放多少」的预览；
* :class:`DisposalTaskManager` —— 后台线程执行，前端轮询进度；
* :func:`run_restore_task` / :func:`run_empty_task` —— 复用 ``restore.py``。

安全约定与 CLI 完全一致：受保护路径不动、隔离区副本不当保留项、内容复核、
manifest 先写后移动。Web 只是换了个入口，不新增任何判定规则。
"""

from __future__ import annotations

import ntpath
import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..apply import ApplyOptions, ApplyStats, DisposalPlan, ExecutionError, build_plan, execute_plan
from ..console import capture
from ..contracts import (
    ManifestEntry,
    ReportFingerprint,
    RestoreToken,
    digest_json,
    manifests_digest,
    ns_to_json,
)
from ..report import ReportDocument, load_report
from ..report_state import EffectiveState, record_apply_result
from ..restore import (
    JOURNAL_SUFFIX,
    MANIFEST_SCAN_LIMIT,
    EmptyOptions,
    EmptyStats,
    RestoreError,
    RestoreOptions,
    RestoreStats,
    discover_manifests,
    inspect_trash,
    load_manifest,
    run_empty,
    run_restore,
    trash_fingerprint,
    validate_action,
)
from ..safety import CanonicalCache, canonical
from ..trash import TrashBusy, TrashError, TrashLock
from ..units import format_size, iso_from_mtime
from ..win32 import long_path

MAX_TASKS = 20
# 超过这个规模的处置要求前端输入 DELETE 二次确认（与 CLI 的 empty 一致）
CONFIRM_THRESHOLD_FILES = 20
CONFIRM_THRESHOLD_BYTES = 1 << 30
#: 一次处置超过这么多组，同样要求输入 DELETE：单看文件数会漏掉「全是小组」
#: 但涉及上千个目录、几乎无法人工复核的批量操作。
CONFIRM_THRESHOLD_GROUPS = 100
#: 还原预览的读取边界：拒绝静默截断，超出部分会在结果里标记 truncated。
#: 与状态回填共用 ``restore.MANIFEST_SCAN_LIMIT``：两处上限不一致会让
#: 「预览看到 N 批、执行只认前 200 批」的批次静默丢失。
MAX_PREVIEW_MANIFESTS = MANIFEST_SCAN_LIMIT
MAX_PREVIEW_MANIFEST_BYTES = 64 * 1024 * 1024
#: 单个预览最多逐动作校验多少个动作；超出时结果标记 truncated，前端禁用还原。
MAX_PREVIEW_ACTIONS = 5000


class RestoreScopeError(RuntimeError):
    """组级还原范围不合法：组不存在、没有处置记录，或 manifest 与报告不符。"""


@dataclass(slots=True)
class DirectoryBucket:
    directory: str
    files: int
    bytes: int


@dataclass(slots=True)
class PreviewPayload:
    """执行前预览：用户必须能看清「按目录/扩展名聚合后要动什么」。"""

    groupCount: int
    fileCount: int
    freedBytes: int
    freedText: str
    requiresConfirmation: bool
    skippedByReason: list[dict[str, Any]]
    missingFiles: int
    estimatedSeconds: int
    byDirectory: list[dict[str, Any]]
    byExtension: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    keepMode: str
    trash: str
    dryRun: bool
    #: 逐组明细（M4-B3）：keeper、removals、freed、skipped code。前端抽屉
    #: 直接渲染这份，不再自己推导「保留谁、移走谁」。
    groups: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "groupCount": self.groupCount,
            "fileCount": self.fileCount,
            "freedBytes": self.freedBytes,
            "freedText": self.freedText,
            "requiresConfirmation": self.requiresConfirmation,
            "skippedByReason": self.skippedByReason,
            "missingFiles": self.missingFiles,
            "estimatedSeconds": self.estimatedSeconds,
            "byDirectory": self.byDirectory,
            "byExtension": self.byExtension,
            "skipped": self.skipped,
            "keepMode": self.keepMode,
            "trash": self.trash,
            "dryRun": self.dryRun,
            "groups": self.groups,
        }


#: 内容复核的粗略耗时（5400rpm HDD 串行实测约 78ms/文件）。只用于给用户一个
#: 量级，不能当作承诺：SSD 上会快一个数量级，网络盘上会更慢。
SECONDS_PER_FILE_VERIFY = 0.078
SECONDS_PER_FILE_MOVE = 0.012


def _missing_files(plan: DisposalPlan) -> int:
    """快速检查待移动文件是否仍然存在（目录级 scandir，避免逐文件 stat）。"""
    directory_cache: dict[str, set[str]] = {}
    missing = 0
    for planned in plan.groups:
        for cluster in planned.removals:
            for item in cluster:
                directory = ntpath.dirname(item.path)
                key = os.path.normcase(directory)
                names = directory_cache.get(key)
                if names is None:
                    names = set()
                    try:
                        with os.scandir(long_path(directory)) as iterator:
                            for entry in iterator:
                                names.add(os.path.normcase(entry.name))
                    except (OSError, ValueError):
                        # NUL 等非法路径会抛 ValueError；预览不能因此整页 500
                        names = set()
                    directory_cache[key] = names
                if os.path.normcase(ntpath.basename(item.path)) not in names:
                    missing += 1
    return missing


def _directory_key(path: str, depth: int) -> str:
    """把目录压成「盘符 + 末尾 depth 层」，中间省略。

    取**开头**几层会把用户目录塌成一条：``C:\\Users\\me`` 下面 Downloads、
    Documents、Desktop 全归一处，预览就失去意义。取末尾几层才是用户认得的
    位置（``C:\\…\\me\\Downloads``），条数也仍然有界。
    """
    parts = [part for part in ntpath.dirname(path).split(ntpath.sep) if part]
    if not parts:
        return path
    drive, rest = parts[0], parts[1:]
    if len(rest) <= depth:
        return ntpath.sep.join(parts)
    return ntpath.sep.join([drive, "…", *rest[-depth:]])


def _aggregate(
    document: ReportDocument, plan: DisposalPlan, *, depth: int = 2
) -> tuple[list[DirectoryBucket], Counter[str], Counter[str]]:
    """按目录（取末尾 depth 层）与扩展名聚合待移动文件。"""
    directories: Counter[str] = Counter()
    directory_bytes: Counter[str] = Counter()
    extensions: Counter[str] = Counter()
    extension_bytes: Counter[str] = Counter()

    by_id = {group.id: group for group in document.groups}
    for planned in plan.groups:
        group = by_id.get(planned.group_id)
        if group is None:
            continue
        for cluster in planned.removals:
            for item in cluster:
                key = _directory_key(item.path, depth)
                size = item.size_on_disk if item.size_on_disk is not None else group.size
                directories[key] += 1
                directory_bytes[key] += size
                extension = ntpath.splitext(item.path)[1].lower() or "(无扩展名)"
                extensions[extension] += 1
                extension_bytes[extension] += size

    buckets = [
        DirectoryBucket(directory=key, files=count, bytes=directory_bytes[key])
        for key, count in directories.most_common(12)
    ]
    return buckets, extensions, extension_bytes


def build_preview(
    document: ReportDocument,
    options: ApplyOptions,
    group_ids: list[int] | None = None,
    *,
    plan: DisposalPlan | None = None,
) -> PreviewPayload:
    """算出预览；不写任何文件。

    ``plan`` 允许调用方传入已经算好的计划：预览端点要同时生成计划令牌，
    重算一次 ``build_plan`` 不仅慢，还可能因为磁盘状态在两次调用之间变化
    而让「预览数字」与「令牌内容」不一致。
    """
    if plan is None:
        plan = build_plan(document, options, group_ids)
    buckets, extensions, extension_bytes = _aggregate(document, plan)
    file_count = plan.file_count
    freed = plan.freed_bytes
    reason_counts = Counter(reason for _, reason in plan.skipped)
    per_file = SECONDS_PER_FILE_MOVE + (SECONDS_PER_FILE_VERIFY if options.verify_content else 0.0)
    return PreviewPayload(
        groupCount=plan.group_count,
        fileCount=file_count,
        freedBytes=freed,
        freedText=format_size(freed),
        requiresConfirmation=(
            file_count > CONFIRM_THRESHOLD_FILES
            or freed > CONFIRM_THRESHOLD_BYTES
            # 与 plan.plan_requires_confirmation 同一口径（>=）：执行端把
            # MAX_BATCH_GROUPS=100 当上限，恰好 100 组是最坏情况，正该确认。
            # 两处用不同比较符，将来调大 CONFIRM_THRESHOLD_FILES 后会出现
            # 「预览不弹确认、执行却要确认」的死路。
            or plan.group_count >= CONFIRM_THRESHOLD_GROUPS
        ),
        skippedByReason=[
            {"reason": reason, "groups": count} for reason, count in reason_counts.most_common(12)
        ],
        missingFiles=_missing_files(plan) if file_count else 0,
        estimatedSeconds=int(file_count * per_file),
        byDirectory=[
            {"directory": bucket.directory, "files": bucket.files, "bytes": bucket.bytes, "text": format_size(bucket.bytes)}
            for bucket in buckets
        ],
        byExtension=[
            {"extension": extension, "files": count, "bytes": extension_bytes[extension], "text": format_size(extension_bytes[extension])}
            for extension, count in extensions.most_common(10)
        ],
        skipped=[{"groupId": group_id, "reason": reason} for group_id, reason in plan.skipped],
        keepMode=plan.mode,
        trash=options.trash_dir,
        dryRun=options.dry_run,
        groups=_planned_groups_payload(document, plan),
    )


def _planned_groups_payload(document: ReportDocument, plan: DisposalPlan) -> list[dict[str, Any]]:
    """逐组明细：保留谁、移走谁、释放多少、被跳过时的稳定码。

    ``keepPath`` 用 ``choose_keep`` 在保留簇里选代表路径 —— 与 ``build_plan_token``
    写入令牌的 ``items[].keepPath`` 完全同一个函数，抽屉里看到的就是执行时
    会保留的那一份。
    """
    from ..apply import choose_keep

    by_id = {group.id: group for group in document.groups}
    rows: list[dict[str, Any]] = []
    for planned in plan.groups:
        group = by_id.get(planned.group_id)
        size = group.size if group is not None else 0
        keeper = choose_keep(planned.keep, plan.mode)
        rows.append(
            {
                "groupId": planned.group_id,
                "keepPath": keeper.path,
                "keepPaths": [item.path for item in planned.keep],
                "removals": [
                    {
                        "path": item.path,
                        "size": item.size_on_disk if item.size_on_disk is not None else size,
                    }
                    for cluster in planned.removals
                    for item in cluster
                ],
                "filesToMove": planned.files_to_move,
                "freedBytes": planned.freed_bytes,
                "freedText": format_size(planned.freed_bytes),
                "skipped": None,
            }
        )
    for group_id, reason in plan.skipped:
        rows.append(
            {
                "groupId": group_id,
                "keepPath": None,
                "keepPaths": [],
                "removals": [],
                "filesToMove": 0,
                "freedBytes": 0,
                "freedText": format_size(0),
                # 稳定码：前端按码给文案，不解析中文
                "skipped": _skip_code(reason),
                "skippedReason": reason,
            }
        )
    rows.sort(key=lambda row: row["groupId"])
    return rows


def _skip_code(reason: str) -> str:
    """把内部跳过原因映射成稳定机器码（预览的 ``skipped`` 字段）。

    只有 ``report_changed``/``plan_changed`` 这类变化才是 409；逐组跳过是
    预览结果的一部分，用 ``skipped_reason`` 之外的短码即可。契约 §5.2 的
    ``groups[].skipped`` 是人话，这里给前端的是可 switch 的标识。
    """
    if "已处置" in reason or "已忽略" in reason:
        return "already_handled"
    if "非确认组" in reason:
        return "not_confirmed"
    if "忽略目录" in reason:
        return "ignored"
    if "阈值" in reason:
        return "below_min_savings"
    if "基准目录" in reason:
        return "reference"
    if "受保护" in reason:
        return "protected"
    if "隔离区" in reason:
        return "in_trash"
    if "硬链接" in reason or "只有一份物理数据" in reason:
        return "single_cluster"
    if "保留项" in reason:
        return "invalid_keeper"
    return "not_actionable"


@dataclass
class DisposalTask:
    """一次处置/还原/清空任务的状态快照。"""

    id: str
    kind: str  # apply / restore / empty
    state: str = "running"  # running / succeeded / failed / cancelled
    phase: str = "planning"
    total_groups: int = 0
    processed_groups: int = 0
    moved_files: int = 0
    moved_bytes: int = 0
    #: 还原任务的统计。moved_* 只用于 apply，restore 单独一组字段，避免前端
    #: 把「还原了 3 个」误读成「移动了 3 个到隔离区」。
    restored_files: int = 0
    restored_bytes: int = 0
    already_restored: int = 0
    missing_files: int = 0
    #: 清空隔离区任务的统计。``emptied_bytes`` 只算真正释放的物理占用。
    emptied_files: int = 0
    emptied_bytes: int = 0
    emptied_logical_bytes: int = 0
    emptied_allocated_bytes: int = 0
    shared_files: int = 0
    shared_bytes: int = 0
    state_synced: bool = True
    skipped_files: int = 0
    failed_files: int = 0
    message: str | None = None
    error: str | None = None
    trash: str = ""
    report_path: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    #: 终态时供前端就地更新视图：哪些组已处置 / 部分处置 / 仍未处理
    handled_group_ids: list[int] = field(default_factory=list)
    partial_group_ids: list[int] = field(default_factory=list)
    remaining_group_ids: list[int] = field(default_factory=list)
    state_written: bool = True
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def snapshot(self) -> dict[str, Any]:
        elapsed = (self.finished_at or time.time()) - self.started_at
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "phase": self.phase,
            "totalGroups": self.total_groups,
            "processedGroups": self.processed_groups,
            "movedFiles": self.moved_files,
            "movedBytes": self.moved_bytes,
            "movedText": format_size(self.moved_bytes),
            "restoredFiles": self.restored_files,
            "restoredBytes": self.restored_bytes,
            "restoredText": format_size(self.restored_bytes),
            "alreadyRestored": self.already_restored,
            "missingFiles": self.missing_files,
            "emptiedFiles": self.emptied_files,
            "emptiedBytes": self.emptied_bytes,
            "emptiedText": format_size(self.emptied_bytes),
            "emptiedLogicalBytes": self.emptied_logical_bytes,
            "emptiedAllocatedBytes": self.emptied_allocated_bytes,
            "sharedFiles": self.shared_files,
            "sharedBytes": self.shared_bytes,
            "stateSynced": self.state_synced,
            "skippedFiles": self.skipped_files,
            "failedFiles": self.failed_files,
            "message": self.message,
            "error": self.error,
            "trash": self.trash,
            "reportPath": self.report_path,
            "durationMs": int(elapsed * 1000),
            # 与扫描任务一致：刷新后接管时前端需要绝对时间，而不是只相对耗时
            "startedAt": _iso(self.started_at),
            "finishedAt": _iso(self.finished_at),
            "handledGroupIds": list(self.handled_group_ids),
            "partialGroupIds": list(self.partial_group_ids),
            "remainingGroupIds": list(self.remaining_group_ids),
            "stateWritten": self.state_written,
        }


class DisposalTaskManager:
    """后台执行处置任务；与扫描任务管理器并行存在、互不干扰。"""

    def __init__(self) -> None:
        self._tasks: dict[str, DisposalTask] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str) -> DisposalTask | None:
        return self._tasks.get(task_id)

    def cancel(self, task_id: str) -> bool:
        """请求停止一个 apply 任务；只在组边界生效（不会把一组拆开）。"""
        task = self._tasks.get(task_id)
        if task is None or task.state != "running" or task.kind != "apply":
            return False
        task.cancel_event.set()
        return True

    def last(self) -> DisposalTask | None:
        with self._lock:
            if not self._tasks:
                return None
            return max(self._tasks.values(), key=lambda task: task.started_at)

    def snapshots(self, limit: int = MAX_TASKS) -> list[dict[str, Any]]:
        """最近的任务快照，按开始时间倒序；与 ``ScanTaskManager.snapshots`` 同形。"""
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda task: task.started_at, reverse=True)
            tasks = tasks[: max(1, int(limit))]
        return [task.snapshot() for task in tasks]

    def is_busy(self, trash: str) -> bool:
        """隔离区是否正被占用。

        同时看两处：本进程里仍有 running 任务，或锁文件被别的进程（CLI /
        第二个实例）独占。只用 ``running_for`` 会漏掉后者 —— 那样 /api/apply
        会在消耗掉计划之后才在 start_apply 里报 trash_busy，用户被迫重新预览。

        隔离区本身不可用（无权限、盘符无效、父目录建不了）不是 busy，而是
        ``TrashError``：调用方据此报 ``trash_invalid``，用户才知道要换目录，
        而不是无限等待一个永远不会结束的「任务」。

        用 ``probe_busy`` 而非 ``acquire``：后者会建父目录和锁文件，在并发
        双击失败的请求里留下磁盘副作用。
        """
        if self.running_for(trash) is not None:
            return True
        try:
            return TrashLock(trash).probe_busy()
        except OSError as exc:
            raise TrashError(f"隔离区不可用：{exc}") from exc

    def running_for(self, trash: str) -> DisposalTask | None:
        """同一隔离区上仍在跑的任务（本进程内）。"""
        target = _trash_key(trash)
        with self._lock:
            for task in self._tasks.values():
                if task.state != "running":
                    continue
                if _trash_key(task.trash) == target:
                    return task
        return None

    def _new(self, kind: str, *, trash: str, report_path: str = "") -> DisposalTask:
        task = DisposalTask(id=str(uuid.uuid4()), kind=kind, trash=trash, report_path=report_path)
        with self._lock:
            self._prune()
            self._tasks[task.id] = task
        return task

    def _prune(self) -> None:
        if len(self._tasks) < MAX_TASKS:
            return
        finished = sorted(
            (task for task in self._tasks.values() if task.state != "running"),
            key=lambda task: task.started_at,
        )
        for task in finished[: len(self._tasks) - MAX_TASKS + 1]:
            self._tasks.pop(task.id, None)

    def _claim(self, kind: str, trash: str, report_path: str = "") -> tuple[DisposalTask, TrashLock]:
        """登记任务并**同步**占住隔离区锁。

        锁必须在返回前拿到：放到后台线程里抢锁的话，两个请求都会拿到 200，
        用户看到两个「进行中」，后到的那个才默默失败。
        """
        if self.running_for(trash) is not None:
            raise TrashBusy(f"该隔离区已有任务在执行：{trash}")
        lock = TrashLock(trash)
        lock.acquire()
        try:
            task = self._new(kind, trash=trash, report_path=report_path)
        except BaseException:
            lock.release()
            raise
        return task, lock

    # --- 启动 -------------------------------------------------------

    def start_apply(
        self,
        document: ReportDocument,
        options: ApplyOptions,
        group_ids: list[int] | None,
        *,
        plan: DisposalPlan | None = None,
    ) -> DisposalTask:
        task, lock = self._claim("apply", options.trash_dir, str(document.path))
        try:
            thread = threading.Thread(
                target=self._run_apply,
                args=(task, document, options, group_ids, lock, plan),
                name=f"dupfind-apply-{task.id[:8]}",
                daemon=True,
            )
            thread.start()
        except BaseException:
            # 线程没能起来时锁还握在手里：不释放会让这个隔离区永久 busy，
            # 任务也会永远停在 running。
            task.error = "无法启动后台任务"
            task.phase = "done"
            task.finished_at = time.time()
            task.state = "failed"
            lock.release()
            raise
        return task

    def start_restore(
        self,
        target: str,
        options: RestoreOptions,
        *,
        report_path: str = "",
        before_run: Callable[[], None] | None = None,
    ) -> DisposalTask:
        """启动还原任务；``before_run`` 在**拿到锁之后、动任何文件之前**执行。

        M3-S6 的锁内复核（重算隔离区指纹与 manifest 签名、比对令牌）必须
        在这里跑：预览校验与取锁之间的窗口里，另一个标签页可能已经清空或
        还原了隔离区。复核失败时任务不启动、锁立即释放，磁盘零变化。
        """
        task, lock = self._claim("restore", target, report_path)
        try:
            if before_run is not None:
                before_run()
        except BaseException:
            lock.release()
            self._discard(task)
            raise
        try:
            thread = threading.Thread(
                target=self._run_restore,
                args=(task, target, options, lock),
                name=f"dupfind-restore-{task.id[:8]}",
                daemon=True,
            )
            thread.start()
        except BaseException:
            # 与 start_apply 一致：线程没能起来时必须放锁，否则该隔离区永久 busy
            task.error = "无法启动后台任务"
            task.phase = "done"
            task.finished_at = time.time()
            task.state = "failed"
            lock.release()
            raise
        return task

    def start_empty(
        self,
        trash: str,
        options: EmptyOptions,
        *,
        before_run: Callable[[], None] | None = None,
    ) -> DisposalTask:
        """启动清空任务；``before_run`` 在锁内、删除任何文件之前执行。"""
        task, lock = self._claim("empty", trash)
        try:
            if before_run is not None:
                before_run()
        except BaseException:
            lock.release()
            self._discard(task)
            raise
        try:
            thread = threading.Thread(
                target=self._run_empty,
                args=(task, trash, options, lock),
                name=f"dupfind-empty-{task.id[:8]}",
                daemon=True,
            )
            thread.start()
        except BaseException:
            task.error = "无法启动后台任务"
            task.phase = "done"
            task.finished_at = time.time()
            task.state = "failed"
            lock.release()
            raise
        return task

    def _discard(self, task: DisposalTask) -> None:
        """启动前校验失败：任务从未运行，不该留在任务列表里冒充一次处置。"""
        with self._lock:
            self._tasks.pop(task.id, None)

    # --- 执行 -------------------------------------------------------

    def _run_apply(
        self,
        task: DisposalTask,
        document: ReportDocument,
        options: ApplyOptions,
        group_ids: list[int] | None,
        lock: TrashLock,
        plan: DisposalPlan | None = None,
    ) -> None:
        # execute_plan 会逐组打印处置明细（CLI 需要）；Web 下收进线程局部缓冲区，
        # 避免污染服务端日志，也不会像 redirect_stdout 那样改全局 sys.stdout。
        # stats 在 execute_plan 之外持有：中途抛异常时，已经移动的文件数只存在
        # 这个对象里。拿不到它就会向用户报「移动 0 个」，而文件其实在隔离区，
        # 用户既不知道要还原，也可能直接去清空。
        stats = ApplyStats()
        # 终态（succeeded/failed/cancelled）直到 finally 复制完统计后才发布：
        # 否则轮询可能先看到「成功、移动 0 个」，前端会失去还原入口
        outcome = "failed"
        try:
            # 计划要么来自预览令牌（只认这一份），要么在这里现算（CLI 等价调用）。
            # 给了计划就绝不重算：否则用户在预览里改的 keeper 会被执行端悄悄覆盖。
            if plan is None:
                plan = build_plan(document, options, group_ids)
            task.total_groups = plan.group_count
            task.phase = "applying"
            if plan.group_count == 0:
                task.message = "没有可处置的确认组"
                outcome = "succeeded"
            else:
                with capture():
                    execute_plan(
                        document,
                        plan,
                        options,
                        on_progress=lambda done, total: self._progress(task, done, total),
                        stats=stats,
                        should_stop=task.cancel_event.is_set,
                    )
                if stats.cancelled:
                    outcome = "cancelled"
                    task.message = f"已停止：完成 {len(stats.processed_group_ids)} / {plan.group_count} 组"
                elif stats.failed_files:
                    task.error = f"{stats.failed_files} 个文件移动失败"
                elif stats.moved_files == 0 and stats.skipped_files:
                    # 预览说「会移动 N 个」，执行却一个都没动：文件在预览后被
                    # 改过（mtime/大小/内容）、被移走或进了受保护目录，预检把
                    # 它们全跳过了。必须说清楚，否则用户看到「完成、移动 0 个」
                    # 会以为工具坏了，或者以为已经清理干净。
                    outcome = "succeeded"
                    task.message = (
                        f"没有移动任何文件：{stats.skipped_files} 个文件在执行前复核时被跳过"
                        "（可能在预览后已被修改、移动或位于受保护目录），请重新扫描后再处置"
                    )
                else:
                    outcome = "succeeded"
        except (ExecutionError, TrashError, RestoreError, OSError) as exc:
            task.error = str(exc)
        except Exception as exc:  # 后台任务必须把错误落到任务状态里
            task.error = f"{type(exc).__name__}: {exc}"
        finally:
            # 无论成功失败，都如实报告已经移动了多少 —— 前端据此决定是否
            # 提供「还原 / 清空隔离区」入口
            task.moved_files = stats.moved_files
            task.moved_bytes = stats.moved_bytes
            task.skipped_files = stats.skipped_files
            task.failed_files = stats.failed_files
            task.handled_group_ids = [
                group_id for group_id, (state, _, _) in stats.group_results.items() if state == "handled"
            ]
            task.partial_group_ids = [
                group_id for group_id, (state, _, _) in stats.group_results.items() if state == "partial"
            ]
            if plan is not None:
                processed = set(stats.processed_group_ids)
                task.remaining_group_ids = [
                    item.group_id for item in plan.groups if item.group_id not in processed
                ]
            if stats.group_results:
                try:
                    if not record_apply_result(document, stats.group_results, manifest=stats.manifest_path):
                        task.state_written = False
                except OSError:
                    task.state_written = False
                if not task.state_written:
                    note = "处置状态未能写入；下次加载报告时这些组可能仍显示为待处理"
                    task.message = f"{task.message}（{note}）" if task.message else note
            task.phase = "done"
            task.finished_at = time.time()
            task.state = outcome
            lock.release()

    def _progress(self, task: DisposalTask, done: int, total: int) -> None:
        task.processed_groups = done
        task.total_groups = total

    def _run_restore(
        self, task: DisposalTask, target: str, options: RestoreOptions, lock: TrashLock
    ) -> None:
        # run_restore / run_empty 是给 CLI 写的，直接 print 到 stdout。Web 下把
        # 这些输出收进线程局部缓冲区，既避免污染服务端日志，也能在失败时当作诊断信息。
        stats = RestoreStats()
        outcome = "failed"
        try:
            task.phase = "restoring"
            with capture():
                code = run_restore(target, options, stats=stats)
            task.message = "还原完成" if code == 0 else ("没有可还原的动作" if code == 1 else "部分动作失败")
            if not stats.state_synced:
                note = "处置状态未能同步；页面可能仍把这些组显示为已处置"
                task.message = f"{task.message}（{note}）"
            elif stats.unreadable_manifests:
                task.message = f"{task.message}（跳过 {stats.unreadable_manifests} 份无法读取的记录）"
            outcome = "failed" if code == 2 else "succeeded"
        except (RestoreError, OSError) as exc:
            task.error = str(exc)
        except Exception as exc:
            task.error = f"{type(exc).__name__}: {exc}"
        finally:
            # 与 apply 一样：统计先于终态发布，前端轮询到 succeeded 时数字已经就绪
            task.restored_files = stats.restored
            task.restored_bytes = stats.restored_bytes
            task.already_restored = stats.already_restored
            task.missing_files = stats.missing
            task.skipped_files = stats.skipped
            task.failed_files = stats.failed
            task.state_synced = stats.state_synced
            task.phase = "done"
            task.finished_at = time.time()
            # 终态最后发布：轮询看到 succeeded 时其余字段都已就绪
            task.state = outcome
            lock.release()

    def _run_empty(
        self, task: DisposalTask, trash: str, options: EmptyOptions, lock: TrashLock
    ) -> None:
        stats = EmptyStats()
        # BaseException 穿透时 finally 也不能把任务发布成 succeeded。
        outcome = "failed"
        try:
            task.phase = "emptying"
            with capture() as output:
                code = run_empty(trash, options, stats=stats)
            if code == 0:
                outcome = "succeeded"
                task.message = f"隔离区已清空，实际释放 {format_size(stats.removed_bytes)}"
                if stats.shared_files:
                    # 外部硬链接会让「实际释放」为 0，必须解释原因。
                    task.message += (
                        f"（{stats.shared_files} 个文件的硬链接仍在隔离区外，"
                        f"{format_size(stats.shared_bytes)} 未真正释放）"
                    )
            elif code == 1:
                # run_empty 只在「隔离区目录不存在」时返回 1；空目录返回 0。
                outcome = "failed"
                task.error = "隔离区目录不存在，可能已被删除"
            else:
                outcome = "failed"
                task.message = "部分文件删除失败"
            if code == 2:
                # 把逐文件的失败原因带给前端。只说「部分文件删除失败」，用户
                # 不知道是哪个文件、为什么删不掉，也就无从处理。
                task.error = _failure_detail(output.getvalue())
        except (RestoreError, OSError) as exc:
            outcome = "failed"
            task.error = str(exc)
        except Exception as exc:
            outcome = "failed"
            task.error = f"{type(exc).__name__}: {exc}"
        finally:
            # 统计先于终态发布：轮询看到 succeeded 时数字已就绪，state 最后写。
            task.emptied_files = stats.removed_files
            task.emptied_bytes = stats.removed_bytes
            task.emptied_logical_bytes = stats.removed_logical_bytes
            task.emptied_allocated_bytes = stats.removed_allocated_bytes
            task.shared_files = stats.shared_files
            task.shared_bytes = stats.shared_bytes
            task.failed_files = stats.failed
            task.phase = "done"
            task.finished_at = time.time()
            task.state = outcome
            lock.release()


def _iso(timestamp: float | None) -> str | None:
    """任务时间戳转本地 ISO；未结束/非法值为 null，绝不让它拖垮整个快照。"""
    if timestamp is None:
        return None
    try:
        return iso_from_mtime(timestamp)
    except (OSError, OverflowError, ValueError):
        return None


def _failure_detail(output: str, limit: int = 5) -> str:
    """从 CLI 输出里挑出 ``[失败]`` 行，作为给用户看的原因。"""
    lines = [line.strip() for line in output.splitlines() if "[失败]" in line]
    if not lines:
        return "部分文件删除失败"
    shown = lines[:limit]
    if len(lines) > limit:
        shown.append(f"…… 另有 {len(lines) - limit} 个")
    return "\n".join(shown)


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _trash_key(path: str) -> str:
    """同一物理隔离区的 junction / 8.3 短名写法必须落到同一个键。"""
    try:
        return canonical(path)
    except (OSError, ValueError):
        return _path_key(path)


def _manifest_report_key(document) -> str | None:
    """manifest 的 report 只认绝对路径；相对路径是旧版产物，无法可靠归属。"""
    if not document.report:
        return None
    text = document.report.replace("/", "\\")
    drive, _ = ntpath.splitdrive(text)
    if not ntpath.isabs(text) or not drive:
        return None
    try:
        return _path_key(text)
    except (OSError, ValueError):
        return None


def _restore_group_sources(document: ReportDocument) -> dict[int, frozenset[str]]:
    """每个组的文件路径集合，用于确认 manifest 动作确实属于当前报告的该组。"""
    return {
        group.id: frozenset(_path_key(item.path) for item in group.files)
        for group in document.groups
    }


def restore_target_groups(
    document: ReportDocument, state: EffectiveState, group_ids: list[int] | None
) -> list[int]:
    """这份报告的还原目标组。

    状态文件丢失时 ``load_effective_state`` 会用 manifest 回填组号；如果报告
    被重新扫描过，回填出的旧组号可能已经不存在于当前报告。这里必须与报告
    的组集合求交 —— 否则下游会用旧组号索引只包含报告组的映射。
    """
    eligible = {
        group_id
        for group_id, record in state.groups.items()
        if record.state in ("handled", "partial")
    }
    report_group_ids = {group.id for group in document.groups}
    if group_ids is None:
        return sorted(eligible & report_group_ids)
    wanted = sorted(set(group_ids))
    for group_id in wanted:
        if group_id not in report_group_ids:
            raise RestoreScopeError(f"报告中不存在第 {group_id} 组")
        if group_id not in eligible:
            raise RestoreScopeError(f"第 {group_id} 组没有可还原的处置记录")
    return wanted


def restore_trash_candidates(document: ReportDocument, state: EffectiveState) -> list[str]:
    """这份报告的处置记录可能落在哪些隔离区。

    默认隔离区 + 状态文件里每条 handled/partial 记录的 manifest 父目录。
    状态文件丢失后仍能从 manifest 回填的组也带 manifest 路径，因此自定义
    隔离区同样能被发现；完全无法归属的旧批次由 CLI 整区还原兜底。
    """
    candidates: list[str] = []
    try:
        candidates.append(default_trash_for(document.root))
    except RestoreError:
        pass
    try:
        recorded = recorded_trash(document)
    except RestoreError:
        recorded = None
    if recorded is not None:
        # 报告记录的隔离区也要扫：状态文件丢失后，Web 仍能按 manifest 回填。
        candidates.append(recorded)
    for record in state.groups.values():
        if record.state not in ("handled", "partial") or not record.manifest:
            continue
        parent = ntpath.dirname(record.manifest)
        if parent:
            candidates.append(parent)
    result: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            absolute = ntpath.abspath(path)
        except (OSError, ValueError):
            continue
        # 同一物理隔离区的 junction / 8.3 短名写法要合并，否则同一批
        # manifest 会被扫描两次，crossTrashGroupIds 把每个组误判成跨隔离区。
        try:
            key = canonical(absolute)
        except (OSError, ValueError):
            key = _path_key(absolute)
        if key in seen:
            continue
        seen.add(key)
        result.append(absolute)
    return result


def _manifest_file_size(path) -> int:
    """预览读取上限要算上 journal：仅 journal 的崩溃记录没有快照文件。"""
    total = 0
    for candidate in (str(path), str(path) + JOURNAL_SUFFIX):
        try:
            total += os.path.getsize(candidate)
        except OSError:
            pass
    return total


def _action_kind(action, trash: str, *, cache: CanonicalCache | None = None) -> str:
    """预览用：这个动作执行时会归入哪一类（与 _restore_one 的顺序一致）。"""
    # 真实执行第一步就是 _validate_action；预览必须先跑同一套校验，否则
    # 非法 dst / 受保护 src 的动作会被算进「将还原」，执行时才报失败。
    if validate_action(action, trash, cache=cache) is not None:
        return "rejected"
    src_exists = os.path.exists(long_path(action.src))
    dst_exists = os.path.exists(long_path(action.dst))
    if src_exists and dst_exists:
        try:
            if os.path.samefile(long_path(action.src), long_path(action.dst)):
                return "already"
        except OSError:
            pass
        # 默认 on_conflict=skip 会跳过；rename/overwrite 才会动
        return "conflict"
    if src_exists and not dst_exists:
        return "already" if action.status == "completed" else "pending"
    if not dst_exists:
        return "missing"
    return "restorable"


def build_restore_preview(
    document: ReportDocument,
    state: EffectiveState,
    group_ids: list[int] | None = None,
) -> dict[str, Any]:
    """报告级/组级还原的只读预览：不写文件、不拿隔离区锁。

    只扫描两种目录：默认隔离区，以及状态文件里记录过的 manifest 父目录。
    不会接受任意路径，避免把用户资料目录里的同名文件当 manifest 读。
    """
    all_eligible = {
        group_id
        for group_id, record in state.groups.items()
        if record.state in ("handled", "partial")
    }
    report_group_ids = {group.id for group in document.groups}
    stale = sorted(all_eligible - report_group_ids)
    targets = restore_target_groups(document, state, group_ids)
    sources = _restore_group_sources(document)
    target_set = set(targets)
    report_key = _path_key(document.path)
    group_files = {group_id: 0 for group_id in targets}
    group_bytes = {group_id: 0 for group_id in targets}
    group_trashes: dict[int, set[str]] = {group_id: set() for group_id in targets}
    collected: list[tuple[int, str, Any, dict[str, Any]]] = []
    #: 真正计入「将还原」的组 -> 承载它们的隔离区集合；用于判定跨区与选指纹
    restorable_trashes: dict[int, set[str]] = {group_id: set() for group_id in targets}
    #: 本次预览实际选中的 manifest（快照绝对路径）与它所在的隔离区
    selected_manifests: dict[str, set[str]] = {}
    unsafe: set[int] = set()
    trashes: list[dict[str, Any]] = []
    unscoped = 0
    truncated = False

    for trash in restore_trash_candidates(document, state):
        bucket: dict[str, Any] = {
            "path": trash,
            "exists": os.path.isdir(trash),
            "files": 0,
            "bytes": 0,
            "groups": 0,
            "groupIds": [],
            "missing": 0,
            "alreadyRestored": 0,
            "skippedPending": 0,
            "conflicts": 0,
            "rejected": 0,
            "unreadable": 0,
            "unscopedManifests": 0,
            "otherReportManifests": 0,
            "truncated": False,
        }
        trashes.append(bucket)
        if not bucket["exists"]:
            continue
        try:
            manifests = discover_manifests(trash)
        except RestoreError:
            # 目录存在但不是隔离区：可能是默认隔离区尚未创建
            continue
        if len(manifests) > MAX_PREVIEW_MANIFESTS:
            manifests = manifests[:MAX_PREVIEW_MANIFESTS]
            bucket["truncated"] = True
            truncated = True
        for path in manifests:
            if len(collected) >= MAX_PREVIEW_ACTIONS:
                bucket["truncated"] = True
                truncated = True
                break
            try:
                # journal-only 记录的「快照路径」并不存在，getsize 要看快照与
                # journal 的总和；否则崩溃恢复记录会被当成不可读跳过。
                if _manifest_file_size(path) > MAX_PREVIEW_MANIFEST_BYTES:
                    bucket["unreadable"] += 1
                    bucket["truncated"] = True
                    truncated = True
                    continue
                manifest = load_manifest(path)
            except (OSError, RestoreError):
                bucket["unreadable"] += 1
                continue
            manifest_key = _manifest_report_key(manifest)
            if manifest_key is None:
                # 旧版相对路径 / 无 report / journal-only：无法可靠归属
                bucket["unscopedManifests"] += 1
                unscoped += 1
                continue
            if manifest_key != report_key:
                # 同一隔离区里其他报告的批次，不是「旧格式」，不能误导用户
                bucket["otherReportManifests"] += 1
                continue
            for action in manifest.restorable:
                if action.group_id in target_set:
                    if len(collected) >= MAX_PREVIEW_ACTIONS:
                        bucket["truncated"] = True
                        truncated = True
                        break
                    collected.append((action.group_id, trash, action, bucket))
                    # manifest.path 是快照路径；journal-only 记录的快照不存在，
                    # 令牌签名仍用同一逻辑批次路径（契约 §4.3）。
                    selected_manifests.setdefault(str(manifest.path), set()).add(trash)
        if len(collected) >= MAX_PREVIEW_ACTIONS:
            break

    for group_id, _, action, _ in collected:
        if _path_key(action.src) not in sources.get(group_id, frozenset()):
            unsafe.add(group_id)

    caches: dict[str, CanonicalCache] = {}
    for group_id, trash, action, bucket in collected:
        if group_id in unsafe:
            continue
        cache = caches.get(trash)
        if cache is None:
            cache = CanonicalCache()
            caches[trash] = cache
        kind = _action_kind(action, trash, cache=cache)
        if kind == "restorable":
            group_files[group_id] += 1
            group_bytes[group_id] += action.size
            group_trashes[group_id].add(trash)
            restorable_trashes[group_id].add(trash)
            bucket["files"] += 1
            bucket["bytes"] += action.size
            continue
        if kind == "already":
            bucket["alreadyRestored"] += 1
        elif kind == "missing":
            bucket["missing"] += 1
        elif kind == "pending":
            bucket["skippedPending"] += 1
        elif kind == "rejected":
            bucket["rejected"] += 1
        else:
            bucket["conflicts"] += 1

    for bucket in trashes:
        bucket["groupIds"] = sorted(
            group_id for group_id in targets if bucket["path"] in group_trashes[group_id]
        )
        bucket["groups"] = len(bucket["groupIds"])

    # 只要收集到任何动作（含 already/missing/conflict），这组就不算「没找到」；
    # 纯幂等收尾的组不能同时被提示成「没有可还原的文件」。
    seen = {group_id for group_id, _, _, _ in collected}
    cross_trash = sorted(
        group_id for group_id, buckets in group_trashes.items() if len(buckets) > 1
    )
    # 不同组分别落在不同隔离区时，单个 RestoreToken 只能绑定一个隔离区：
    # 照签会在执行时只还原第一个隔离区里的组，其余组留在原地却报「还原完成」。
    # 这与「同一组横跨多区」是两回事，必须单独判。
    involved_trashes = sorted(
        {trash for buckets in restorable_trashes.values() for trash in buckets},
        key=os.path.normcase,
    )
    multi_trash = len(involved_trashes) > 1
    groups_payload = [
        {
            "groupId": group_id,
            "files": group_files[group_id],
            "bytes": group_bytes[group_id],
            "text": format_size(group_bytes[group_id]),
        }
        for group_id in targets
        if group_files[group_id] > 0
    ]
    total_files = sum(group_files.values())
    total_bytes = sum(group_bytes.values())
    # 隔离区指纹：预览与执行共用同一份，执行端锁内重算比对。
    # 拿不到指纹（marker 缺失/损坏、目录不存在）不影响「查看」，只是不能还原。
    fingerprint, fingerprint_error = _trash_fingerprint_payload(
        trashes, report_level=group_ids is None
    )
    trash_path = fingerprint["path"] if fingerprint else None
    manifest_signature = None
    if trash_path is not None:
        try:
            # 签名必须与令牌的执行组集合一致：unsafe 组不会签进令牌，执行端
            # 也只按 safe 组重算签名，这里带上它们会让令牌永远复核失败。
            entries = _selected_manifest_entries(
                trash_path, report_key, target_set - unsafe
            )
        except RestoreError:
            entries = []
        manifest_signature = manifests_digest(entries)
    return {
        "reportPath": str(document.path),
        "identityOk": state.identity_ok,
        "manifestTruncated": state.manifest_truncated,
        "groupIds": targets,
        "groups": groups_payload,
        "trashes": trashes,
        "crossTrashGroupIds": cross_trash,
        "unsafeGroupIds": sorted(unsafe),
        "missingGroupIds": sorted(set(targets) - seen - unsafe),
        "staleGroupIds": stale,
        "unscopedManifests": unscoped,
        "totalOtherReportManifests": sum(
            bucket["otherReportManifests"] for bucket in trashes
        ),
        # 状态回填被截断同样算「预览不完整」：仍有更早批次的组没被看到，
        # 前端必须禁用「还原全部」，否则用户会以为已经全还原。
        "truncated": truncated or state.manifest_truncated,
        "totalFiles": total_files,
        "totalBytes": total_bytes,
        "totalText": format_size(total_bytes),
        "totalAlready": sum(bucket["alreadyRestored"] for bucket in trashes),
        "totalRejected": sum(bucket["rejected"] for bucket in trashes),
        "totalUnreadable": sum(bucket["unreadable"] for bucket in trashes),
        "trashFingerprint": fingerprint,
        "trashFingerprintError": fingerprint_error,
        # 跨隔离区的组无法用单个 RestoreToken 表达（契约里 trash 只有一个），
        # 前端必须禁用还原、提示用 CLI；后端签发令牌时也会拒绝（见
        # build_restore_token 的 crossTrash 检查），不能只靠前端自觉。
        "crossTrash": bool(cross_trash),
        # 选中的组分布在多个隔离区（不同组各在一个区）：同样无法用单个令牌
        # 表达，签发层会拒绝。列出涉及的隔离区，前端据此提示「分批还原」。
        "multiTrash": multi_trash,
        "involvedTrashes": involved_trashes,
        "manifestSignature": manifest_signature,
    }


def _manifest_pair_stats(path) -> tuple[int, int]:
    """(快照 + journal 的字节和, 两者较新的 mtimeNs)；缺失的一侧按 0。"""
    total = 0
    latest = 0
    for candidate in (str(path), str(path) + JOURNAL_SUFFIX):
        try:
            info = os.stat(long_path(candidate), follow_symlinks=False)
        except OSError:
            continue
        total += int(info.st_size)
        latest = max(latest, int(info.st_mtime_ns))
    return total, latest


def _selected_manifest_entries(trash: str, report_key: str, group_ids) -> list[ManifestEntry]:
    """本次预览/还原实际选中的 manifest 子集（快照+journal 合并为一行）。

    契约 §4.3：``RestoreToken.manifestSignature`` 只覆盖选中的 manifest 子集，
    而不是整个隔离区 —— 无关批次新增文件不应阻止恢复已选批次。选择规则必须
    在预览与执行两端完全一致：同一份报告、且至少有一个可还原动作落在目标组。
    """
    targets = set(group_ids)
    try:
        manifests = discover_manifests(trash)
    except RestoreError:
        return []
    entries: list[ManifestEntry] = []
    for path in manifests:
        if _manifest_file_size(path) > MAX_PREVIEW_MANIFEST_BYTES:
            continue
        try:
            document = load_manifest(path)
        except (OSError, RestoreError):
            continue
        if _manifest_report_key(document) != report_key:
            continue
        if not any(action.group_id in targets for action in document.restorable):
            continue
        size, mtime_ns = _manifest_pair_stats(path)
        entries.append(ManifestEntry(path=str(document.path), size=size, mtime_ns=mtime_ns))
    return entries


def build_restore_token(
    document: ReportDocument,
    preview: dict[str, Any],
    *,
    on_conflict: str,
    group_ids: list[int],
    report_fingerprint: ReportFingerprint,
) -> RestoreToken:
    """把还原预览固化成 ``RestoreToken``；预览不可还原时拒绝签发。

    ``previewDigest`` 只覆盖决定「会动哪些文件」的稳定字段，剔除耗时、任务
    进度等易变项 —— 否则同一个预览刷新两次就会 digest 不同。
    """
    from ..contracts import ContractError, ErrorCode, TrashFingerprint

    fingerprint_raw = preview.get("trashFingerprint")
    signature = preview.get("manifestSignature")
    if fingerprint_raw is None or signature is None:
        raise ContractError(
            ErrorCode.TRASH_INVALID,
            preview.get("trashFingerprintError") or "隔离区指纹不可用，无法签发还原计划",
            current={"trash": preview.get("trashFingerprintError")},
        )
    trash = TrashFingerprint.from_dict(fingerprint_raw)
    if trash.truncated:
        raise ContractError(
            ErrorCode.TRASH_INVALID,
            "隔离区枚举被截断，无法签发还原计划；请用 CLI 处理",
        )
    if preview.get("truncated"):
        raise ContractError(
            ErrorCode.RESTORE_CHANGED,
            "还原预览不完整（manifest 或动作超出上限），请缩小范围或使用 CLI",
        )
    if preview.get("crossTrash"):
        # 一个 RestoreToken 只能绑定一个隔离区；跨区组照签会在执行时只还原
        # 一半，用户却看到「还原完成」。宁可让 Web 明确拒绝、提示 CLI。
        raise ContractError(
            ErrorCode.RESTORE_CHANGED,
            "有组件的还原记录分布在多个隔离区，Web 无法一次还原；请用 CLI 分别还原",
            current={"crossTrashGroupIds": preview.get("crossTrashGroupIds")},
        )
    if preview.get("multiTrash"):
        # 不同组分别落在不同隔离区：单个令牌只能覆盖一个区，其余组会静默
        # 留在原地，而任务仍报成功。必须拒绝，让用户分批还原。
        raise ContractError(
            ErrorCode.RESTORE_CHANGED,
            "选中的组分布在多个隔离区，Web 一次只能还原一个隔离区；请分批还原或使用 CLI",
            current={"trashes": preview.get("involvedTrashes")},
        )
    preview_digest = digest_json(
        {
            "report": report_fingerprint.to_dict(),
            "trash": trash.to_dict(),
            "manifestSignature": signature,
            "onConflict": on_conflict,
            "groupIds": sorted(int(group_id) for group_id in group_ids),
            "totalFiles": int(preview.get("totalFiles") or 0),
            "totalBytes": int(preview.get("totalBytes") or 0),
        }
    )
    return RestoreToken.create(
        report=report_fingerprint,
        trash=trash,
        manifest_signature=signature,
        on_conflict=on_conflict,
        effective_group_ids=group_ids,
        preview_digest=preview_digest,
        issued_at=datetime.now().astimezone(),
    )


def verify_restore_token(
    token: RestoreToken,
    *,
    trash: str,
    report_key: str,
    group_ids: list[int] | None = None,
) -> None:
    """锁内复核：重算隔离区指纹与 manifest 签名，与令牌比对。

    必须在持有 ``TrashLock`` 时调用。任何变化 → ``restore_changed``：
    用户能做的只有重新预览，与「预览后隔离区被清空/还原」的语义一致。
    """
    from ..contracts import ContractError, ErrorCode

    if group_ids is not None and sorted(int(item) for item in group_ids) != list(
        token.effective_group_ids
    ):
        raise ContractError(
            ErrorCode.GROUP_IDS_REQUIRED,
            "执行请求的 groupIds 与预览时不一致，请重新预览",
            current={"expected": list(token.effective_group_ids)},
        )
    try:
        inspection = inspect_trash(trash)
        current = trash_fingerprint(inspection)
    except (RestoreError, OSError) as exc:
        raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc
    if not token.trash.same_identity(current):
        raise ContractError(
            ErrorCode.RESTORE_CHANGED,
            "隔离区状态已变化（可能被清空或替换），请重新预览还原",
            current=current.to_dict(),
        )
    entries = _selected_manifest_entries(trash, report_key, token.effective_group_ids)
    if manifests_digest(entries) != token.manifest_signature:
        raise ContractError(
            ErrorCode.RESTORE_CHANGED,
            "还原记录在预览后发生了变化，请重新预览",
        )


def _trash_fingerprint_payload(
    trashes: list[dict[str, Any]], *, report_level: bool
) -> tuple[dict[str, Any] | None, str | None]:
    """预览返回的隔离区指纹（还原令牌绑定它）。

    * 组级还原：可能跨多个隔离区，逐个给出，前端执行时必须选一个（契约
      ``RestoreToken.trash`` 只有一个）；这里取第一个有内容的隔离区。
    * 报告级：同样只取第一个；``crossTrashGroupIds`` 已单独提示跨区组。

    返回 ``(fingerprint, error)``：指纹不可得时 ``fingerprint=None`` 并给出
    机器可读原因（``trash_invalid``/``truncated``），前端据此禁用还原按钮。

    优先选「有可直接还原/已在原处文件」的隔离区；只有在完全没有这类文件时，
    才退回「只有冲突文件」的隔离区 —— 后者在「保留两者」下仍可执行，不能
    因为默认 skip 口径把它当成空批次而拒绝签发令牌。
    """
    candidates = [
        bucket
        for bucket in trashes
        if bucket["exists"] and (bucket["files"] or bucket["alreadyRestored"])
    ]
    if not candidates:
        candidates = [
            bucket for bucket in trashes if bucket["exists"] and bucket["conflicts"]
        ]
    for bucket in candidates:
        try:
            inspection = inspect_trash(bucket["path"])
            fingerprint = trash_fingerprint(inspection)
        except (RestoreError, OSError) as exc:
            return None, str(exc)
        if fingerprint.truncated:
            return fingerprint.to_dict(), "truncated"
        return fingerprint.to_dict(), None
    return None, None


def scan_restore_scope(
    document: ReportDocument, trash: str, group_ids: list[int]
) -> set[int]:
    """返回动作与当前报告组不一致的组号（不抛错，供报告级排除）。

    只靠 groupId 不够：状态文件丢失时 ``load_effective_state`` 会用旧 manifest
    回填组号，而报告重扫后组号已经重排。动作的 ``src`` 路径是更硬的证据 ——
    它必须出现在当前报告该组的文件列表里。

    读不出来的 manifest 与执行侧一致地跳过（``run_restore`` 按报告过滤时也
    不会读它）；超过预览上限的 manifest 执行侧却会照常读取，因此必须拒绝，
    不能静默放行未经校验的动作。
    """
    sources = _restore_group_sources(document)
    for group_id in group_ids:
        if group_id not in sources:
            raise RestoreScopeError(f"报告中不存在第 {group_id} 组")
    try:
        manifests = discover_manifests(trash)
    except RestoreError:
        return set()
    if len(manifests) > MAX_PREVIEW_MANIFESTS:
        raise RestoreScopeError(
            f"隔离区 manifest 超过 {MAX_PREVIEW_MANIFESTS} 份，无法安全校验组归属；"
            "请用 CLI 整区还原"
        )
    report_key = _path_key(document.path)
    target_set = set(group_ids)
    unsafe: set[int] = set()
    for path in manifests:
        if _manifest_file_size(path) > MAX_PREVIEW_MANIFEST_BYTES:
            raise RestoreScopeError(
                "隔离区里有超过读取上限的 manifest，无法校验组归属；请用 CLI 整区还原"
            )
        try:
            manifest = load_manifest(path)
        except (OSError, RestoreError):
            continue
        if _manifest_report_key(manifest) != report_key:
            continue
        for action in manifest.restorable:
            if action.group_id in target_set and _path_key(action.src) not in sources[action.group_id]:
                unsafe.add(action.group_id)
    return unsafe


def validate_restore_scope(
    document: ReportDocument, trash: str, group_ids: list[int]
) -> None:
    """执行前的组级安全校验：任何组与当前报告不一致就整批拒绝。"""
    unsafe = scan_restore_scope(document, trash, group_ids)
    if unsafe:
        listed = "、".join(str(group_id) for group_id in sorted(unsafe))
        raise RestoreScopeError(
            f"第 {listed} 组的隔离区记录与当前报告不一致"
            "（报告可能已重新扫描），已拒绝按组还原"
        )


def groups_missing_from_trash(
    document: ReportDocument, trash: str, group_ids: list[int]
) -> list[int]:
    """这些组里，哪些在该隔离区中没有任何可还原动作。

    旧脚本的 ``/api/restore`` 只给 trash + groupIds：``run_restore`` 会静默
    跳过本区没有记录的组，任务仍报成功。这里在取锁后、动文件前补一道校验。
    """
    targets = set(group_ids)
    found: set[int] = set()
    try:
        manifests = discover_manifests(trash)
    except RestoreError:
        return sorted(targets)
    report_key = _path_key(document.path)
    for path in manifests:
        if _manifest_file_size(path) > MAX_PREVIEW_MANIFEST_BYTES:
            continue
        try:
            manifest = load_manifest(path)
        except (OSError, RestoreError):
            continue
        if _manifest_report_key(manifest) != report_key:
            continue
        for action in manifest.restorable:
            if action.group_id in targets:
                found.add(action.group_id)
    return sorted(targets - found)


def validate_trash_path(trash: str) -> str:
    """Web 传入的隔离区路径必须是本地绝对路径（真正的安全判定在 restore.py）。

    相对路径不在这里「顺手解析成当前目录」：隔离区是清空操作的目标，静默
    拼到进程的工作目录上会让用户以为清的是 ``D:\\_dupfind_trash``，实际清的
    是别处。宁可报错让用户写全。
    """
    text = trash.strip()
    if not ntpath.isabs(text):
        raise RestoreError(f"隔离区必须是本地绝对路径: {trash}")
    absolute = ntpath.abspath(text)
    drive, _ = ntpath.splitdrive(absolute)
    if not drive or not drive.endswith(":"):
        raise RestoreError(f"隔离区必须是本地绝对路径: {trash}")
    return absolute


def default_trash_for(root: str) -> str:
    """默认隔离区：``<盘符>:\\_dupfind_trash``；盘符根不可写时退回同盘可写位置。

    标准用户扫 C 盘时写不进 ``C:\\``，直接在 apply 阶段报错太晚 —— 预览里
    显示的可释放空间会全部作废。回退规则见 ``app_paths.resolve_default_trash``。
    """
    from ..app_paths import resolve_default_trash

    try:
        return resolve_default_trash(root)
    except ValueError as exc:
        raise RestoreError(str(exc)) from exc


def recorded_trash(document: ReportDocument) -> str | None:
    """报告里记录过的隔离区（``scan.trash``，可选字段）。

    当前扫描不写这个字段；预留给「扫描时就固定隔离区」的报告。字段缺失或
    为空返回 ``None``，由调用方回退到后端默认解析；字段存在但不合法时抛
    ``RestoreError``，不能静默换成另一个位置 —— 那会让用户以为文件去了
    报告指定的隔离区。
    """
    raw = getattr(document, "raw_scan", None)
    if not isinstance(raw, dict):
        return None
    value = raw.get("trash")
    if value is None:
        return None
    if not isinstance(value, str):
        # 报告写坏了：不能当作「没记录」然后悄悄换到默认位置 —— 用户会以为
        # 文件去了报告指定的隔离区，实际却在别处。
        raise RestoreError(f"报告记录的隔离区必须是本地绝对路径: {value!r}")
    if not value.strip():
        return None
    return validate_trash_path(value)


def report_trash(document: ReportDocument) -> str:
    """这份报告默认使用的隔离区：报告记录优先，否则后端解析默认（含回退）。"""
    recorded = recorded_trash(document)
    if recorded is not None:
        return recorded
    return default_trash_for(document.root)


# ---------------------------------------------------------------------------
# 隔离区中心（M3-S6）
# ---------------------------------------------------------------------------


def trash_center(trash: str | None = None, *, report_path: str | None = None) -> dict[str, Any]:
    """隔离区中心的只读快照：汇总三数 + 逻辑批次 + 指纹。

    ``trash`` 省略时按 ``report_path`` 的盘符派生默认隔离区；两者都缺时
    直接报错 —— 「猜一个隔离区给用户看」正是清空误伤的开端。

    数字口径（每个屏幕只出现一个主数字）：
    * ``reclaimableBytes``：链接闭合的物理占用，是「清空后可释放」；
    * ``bytes``：全部 payload 的物理占用，进技术详情。
    """
    if trash:
        root = validate_trash_path(trash)
    elif report_path:
        try:
            document = load_report(ntpath.abspath(report_path))
        except (OSError, ValueError, RestoreError) as exc:
            raise RestoreError(f"无法读取报告以确定默认隔离区: {exc}") from exc
        root = report_trash(document)
    else:
        raise RestoreError("需要隔离区路径或报告路径")
    exists = os.path.isdir(root)
    payload: dict[str, Any] = {
        "trash": root,
        "exists": exists,
        "fileCount": 0,
        "bytes": 0,
        "reclaimableBytes": 0,
        "logicalBytes": 0,
        "allocatedUnknownFiles": 0,
        "manifestCount": 0,
        "skippedLinks": 0,
        "truncated": False,
        "batches": [],
        "fingerprint": None,
        "fingerprintError": None,
    }
    if not exists:
        payload["reason"] = "not_found"
        return payload
    try:
        inspection = inspect_trash(root)
    except RestoreError as exc:
        # 目录存在但不是合法隔离区（marker/manifest 不合法）
        payload["reason"] = "trash_invalid"
        payload["message"] = str(exc)
        return payload
    payload.update(
        {
            "fileCount": inspection.files,
            "bytes": inspection.allocated_bytes,
            "reclaimableBytes": inspection.reclaimable_bytes,
            "logicalBytes": inspection.logical_bytes,
            "allocatedUnknownFiles": inspection.unmeasured
            + sum(1 for record in inspection.groups.values() if record["unknown"]),
            "manifestCount": inspection.manifest_count,
            "skippedLinks": inspection.skipped_links,
            "truncated": inspection.truncated,
            "batches": [
                {
                    "path": batch.path,
                    "size": batch.size,
                    # 与契约一致：mtimeNs 一律十进制字符串（超过 2^53 的纳秒
                    # 以 JSON 数字进浏览器会丢位）
                    "mtimeNs": ns_to_json(batch.mtime_ns),
                    "modifiedAt": _iso_mtime_ns(batch.mtime_ns),
                    "journalOnly": batch.journal_only,
                    "actions": batch.actions,
                    "report": batch.report,
                }
                for batch in reversed(inspection.batches)
            ],
        }
    )
    try:
        fingerprint = trash_fingerprint(inspection)
    except RestoreError as exc:
        payload["fingerprintError"] = str(exc)
    else:
        payload["fingerprint"] = fingerprint.to_dict()
        if fingerprint.truncated:
            payload["fingerprintError"] = "truncated"
    return payload


def _iso_mtime_ns(mtime_ns: int) -> str | None:
    try:
        return iso_from_mtime(mtime_ns / 1_000_000_000)
    except (OSError, OverflowError, ValueError):
        return None


def build_empty_preview(
    trash: str, *, keep_manifests: bool = True, limit: int = 20
) -> dict[str, Any]:
    """清空预览：文件数、可释放、批次、未登记文件与指纹。

    「未登记文件」= 枚举到的 payload 里，没有出现在任何 manifest 动作 ``dst``
    中的文件。清空会连它们一起删除，用户必须提前看到这个数字。
    """
    root = validate_trash_path(trash)
    if not os.path.isdir(root):
        raise RestoreError(f"隔离区不存在: {root}")
    inspection = inspect_trash(root)
    registered = _registered_payload(root, inspection.manifests)
    unregistered = [
        path
        for path in inspection.payload
        if os.path.normcase(ntpath.abspath(str(path))) not in registered
    ]
    fingerprint_error: str | None = None
    fingerprint: dict[str, Any] | None = None
    try:
        fingerprint = trash_fingerprint(inspection, keep_manifests=keep_manifests).to_dict()
    except RestoreError as exc:
        fingerprint_error = str(exc)
    if inspection.truncated:
        fingerprint_error = "truncated"
    return {
        "trash": root,
        "fileCount": inspection.files,
        "bytes": inspection.allocated_bytes,
        "reclaimableBytes": inspection.reclaimable_bytes,
        "logicalBytes": inspection.logical_bytes,
        "reclaimableText": format_size(inspection.reclaimable_bytes),
        "allocatedUnknownFiles": inspection.unmeasured
        + sum(1 for record in inspection.groups.values() if record["unknown"]),
        "manifestCount": inspection.manifest_count,
        "keepManifests": keep_manifests,
        "skippedLinks": inspection.skipped_links,
        "truncated": inspection.truncated,
        "unregisteredFiles": len(unregistered),
        "unregisteredBytes": sum(_safe_size(path) for path in unregistered),
        "sample": [str(path) for path in inspection.payload[: max(1, int(limit))]],
        "fingerprint": fingerprint,
        "fingerprintError": fingerprint_error,
    }


def _safe_size(path) -> int:
    try:
        return int(os.stat(long_path(str(path)), follow_symlinks=False).st_size)
    except OSError:
        return 0


def _registered_payload(root: str, manifests: list) -> set[str]:
    """manifest 动作登记过的 dst（规范化绝对路径）。

    只用于区分「未登记文件」，不参与任何安全判定：真正的还原校验仍是
    ``validate_action``（镜像路径 + 重解析点）。
    """
    registered: set[str] = set()
    for path in manifests:
        try:
            document = load_manifest(path)
        except (OSError, RestoreError):
            continue
        for action in document.actions:
            try:
                registered.add(os.path.normcase(ntpath.abspath(action.dst)))
            except (OSError, ValueError):
                continue
    return registered


__all__ = [
    "CONFIRM_THRESHOLD_BYTES",
    "CONFIRM_THRESHOLD_FILES",
    "DisposalTask",
    "DisposalTaskManager",
    "PreviewPayload",
    "RestoreScopeError",
    "TrashBusy",
    "TrashLock",
    "build_empty_preview",
    "build_preview",
    "build_restore_preview",
    "build_restore_token",
    "default_trash_for",
    "groups_missing_from_trash",
    "recorded_trash",
    "report_trash",
    "restore_target_groups",
    "restore_trash_candidates",
    "scan_restore_scope",
    "trash_center",
    "validate_restore_scope",
    "validate_trash_path",
    "verify_restore_token",
]
