"""Web 后台扫描任务：线程内跑只读流水线，前端轮询进度并可取消。"""

from __future__ import annotations

import ctypes
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Config, ConfigError, load_config
from ..exclude import exclusion_kind
from ..pipeline import ScanOptions, ScanProgress, run_scan
from ..report import build_report, write_report
from ..units import iso_from_mtime

MAX_TASKS = 20
DEFAULT_THREADS = 4
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3


class TaskError(RuntimeError):
    pass


def _iso(timestamp: float | None) -> str | None:
    """任务时间戳转本地 ISO；未结束/非法值为 null，绝不让它拖垮整个快照。"""
    if timestamp is None:
        return None
    try:
        return iso_from_mtime(timestamp)
    except (OSError, OverflowError, ValueError):
        return None


@dataclass
class ScanTask:
    id: str
    root: str
    report_path: str
    min_size: int
    no_hash: bool
    content_only: bool
    max_depth: int | None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    state: str = "running"
    phase: str = "scanning"
    files_scanned: int = 0
    excluded_dirs: int = 0
    excluded_files: int = 0
    access_denied: int = 0
    errors: int = 0
    candidate_groups: int = 0
    processed_groups: int = 0
    confirmed_groups: int = 0
    partial: bool = False
    error: str | None = None
    coverage: dict[str, int] | None = None
    #: 本次扫描的生效参数快照（与报告 scan.options 同源）
    options: dict[str, Any] | None = None
    #: 当前正在遍历的目录
    current_dir: str = ""
    #: 排除命中按分类码聚合
    exclusions: dict[str, object] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def apply_progress(self, progress: ScanProgress) -> None:
        self.phase = progress.phase
        self.files_scanned = progress.files_scanned
        self.excluded_dirs = progress.excluded_dirs
        self.excluded_files = progress.excluded_files
        self.access_denied = progress.access_denied
        self.errors = progress.errors
        self.candidate_groups = progress.candidate_groups
        self.processed_groups = progress.processed_groups
        self.confirmed_groups = progress.confirmed_groups
        self.partial = progress.partial
        self.current_dir = progress.current_dir
        self.exclusions = {
            code: {
                "dirs": stat.dirs,
                "files": stat.files,
                # 与 report._exclusion_rows 同一口径：有文件级命中就是已知的，
                # 只有「纯目录命中」才是未知。按分类码写死会让任务快照与
                # 最终报告的 filesKnown 互相矛盾。
                "filesKnown": stat.files > 0
                or (stat.dirs == 0 and exclusion_kind(code) == "file"),
            }
            for code, stat in progress.exclusions.items()
        }

    def snapshot(self) -> dict[str, Any]:
        elapsed = (self.finished_at or time.time()) - self.started_at
        return {
            "id": self.id,
            "state": self.state,
            "phase": self.phase,
            "root": self.root,
            "reportPath": self.report_path,
            "filesScanned": self.files_scanned,
            "excludedDirs": self.excluded_dirs,
            "excludedFiles": self.excluded_files,
            "accessDenied": self.access_denied,
            "errors": self.errors,
            "candidateGroups": self.candidate_groups,
            "processedGroups": self.processed_groups,
            "confirmedGroups": self.confirmed_groups,
            "partial": self.partial,
            "error": self.error,
            "coverage": self.coverage,
            "options": self.options,
            "currentDir": self.current_dir,
            "exclusions": self.exclusions,
            "durationMs": int(elapsed * 1000),
            # 刷新后接管任务时，前端要能显示「开始于几点」并判断是否已经
            # 结束了很久；只给 durationMs 做不到。finishedAt 未结束时为 null。
            "startedAt": _iso(self.started_at),
            "finishedAt": _iso(self.finished_at),
            "minSize": self.min_size,
            "noHash": self.no_hash,
            "contentOnly": self.content_only,
        }


class ScanTaskManager:
    """任务生命周期 + 报告文件命名；同一时刻允许多任务（各自独立报告）。"""

    def __init__(
        self,
        report_dir: Path,
        *,
        config: Config | None = None,
        cache_path: Path | None = None,
        threads: int | None = None,
    ) -> None:
        self.report_dir = report_dir
        self._config = config or _load_web_config()
        self._threads = threads or (self._config.threads or DEFAULT_THREADS)
        self._cache_path = cache_path if cache_path is not None else Path(os.path.abspath(".dupfind-cache"))
        self._tasks: dict[str, ScanTask] = {}
        self._lock = threading.Lock()
        self._last_report: str | None = None

    @property
    def config(self) -> Config:
        return self._config

    def last_report(self) -> str | None:
        return self._last_report

    def volumes(self) -> list[str]:
        """本地可选的盘符。

        只用 ``GetDriveTypeW`` 判断，**不要** ``os.path.isdir``：断开的映射网络
        盘（DRIVE_REMOTE）在 isdir 上会等 SMB 超时，实测每个 20 秒以上，整个
        ``/api/meta`` 因此卡住，前端首屏一直空着。GetDriveTypeW 是纯注册表查询，
        毫秒级返回。

        只列固定盘与可移动盘：网络盘与本工具「单卷」的定位不符，且扫描一个
        网络共享代价不可控。
        """
        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        volumes: list[str] = []
        for index in range(26):
            if not mask & (1 << index):
                continue
            candidate = f"{chr(ord('A') + index)}:\\"
            if kernel32.GetDriveTypeW(candidate) in (DRIVE_FIXED, DRIVE_REMOVABLE):
                volumes.append(candidate)
        return volumes

    def start(
        self,
        *,
        root: str,
        min_size: int,
        no_hash: bool,
        content_only: bool,
        max_depth: int | None,
        ignore_dirs: list[str] | tuple[str, ...] = (),
        protection: object = None,
    ) -> ScanTask:
        task_id = str(uuid.uuid4())
        report_path = self.report_dir / f"scan-{time.strftime('%Y%m%d-%H%M%S')}-{task_id[:8]}.json"
        task = ScanTask(
            id=task_id,
            root=root,
            report_path=str(report_path),
            min_size=min_size,
            no_hash=no_hash,
            content_only=content_only,
            max_depth=max_depth,
        )
        with self._lock:
            self._prune()
            self._tasks[task_id] = task
        thread = threading.Thread(
            target=self._run,
            args=(task, tuple(ignore_dirs), protection),
            name=f"dupfind-scan-{task_id[:8]}",
            daemon=True,
        )
        thread.start()
        return task

    def get(self, task_id: str) -> ScanTask | None:
        return self._tasks.get(task_id)

    def snapshots(self, limit: int = MAX_TASKS) -> list[dict[str, Any]]:
        """最近的任务快照，按开始时间倒序。

        在锁内只取任务对象，序列化放在锁外：后台线程仍在改这些字段，
        逐个字段读出来的快照可能新旧混杂，但每个字段本身都是原子的
        （int/str/float 赋值在 CPython 下不会撕裂），且这里只做展示，
        不值得为一致性再复制一份任务状态。
        """
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda task: task.started_at, reverse=True)
            tasks = tasks[: max(1, int(limit))]
        return [task.snapshot() for task in tasks]

    def cancel(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        if task is None or task.state != "running":
            return False
        task.cancel_event.set()
        return True

    def _run(self, task: ScanTask, ignore_dirs: tuple[str, ...] = (), protection: object = None) -> None:
        try:
            self.report_dir.mkdir(parents=True, exist_ok=True)
            options = ScanOptions(
                root=task.root,
                config=self._config,
                min_size=task.min_size,
                sample_size=self._config.sample_size,
                threads=self._threads,
                max_depth=task.max_depth,
                no_hash=task.no_hash,
                content_only=task.content_only,
                ignore_dirs=list(ignore_dirs),
                cache_path=self._cache_path,
                protection=protection,  # type: ignore[arg-type]
                on_progress=task.apply_progress,
                should_stop=task.cancel_event.is_set,
            )
            # 报告里的参数快照必须与真正执行的那份 options 同源，
            # 否则「界面显示按内容核对、报告却写快速模式」这类不一致会误导用户。
            task.options = options.snapshot()
            result = run_scan(options)
            payload = build_report(result.stats, result.groups, options=task.options)
            write_report(task.report_path, payload)
            task.partial = result.stats.partial
            task.coverage = result.stats.coverage
            task.confirmed_groups = sum(1 for group in result.groups if group.status == "confirmed")
            task.candidate_groups = result.candidate_count
            task.state = "cancelled" if result.stats.partial else "succeeded"
            self._last_report = task.report_path
        except Exception as exc:  # 后台任务必须把错误落到任务状态里
            task.state = "failed"
            task.error = str(exc)
        finally:
            task.phase = "done"
            task.finished_at = time.time()

    def _prune(self) -> None:
        if len(self._tasks) < MAX_TASKS:
            return
        finished = sorted(
            (task for task in self._tasks.values() if task.state != "running"),
            key=lambda task: task.started_at,
        )
        for task in finished[: len(self._tasks) - MAX_TASKS + 1]:
            self._tasks.pop(task.id, None)


def _load_web_config() -> Config:
    try:
        return load_config(None)
    except ConfigError:
        return Config()
