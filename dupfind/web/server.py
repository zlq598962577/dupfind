"""FastAPI 应用：单页静态资源 + 扫描/浏览/处置 API。"""

from __future__ import annotations

import ntpath
import os
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..apply import ApplyOptions, ExecutionError
from ..config import ConfigError, load_config
from ..contracts import (
    FRESHNESS_FRESH,
    ContractError,
    ErrorCode,
)
from ..ignore import IgnoreError, IgnoreList, default_ignore_path, update_ignore
from ..report import ReportError, load_report
from ..report_state import load_effective_state, set_manual_group_state
from ..restore import CONFLICT_MODES, EmptyOptions, RestoreError, RestoreOptions
from ..units import parse_size
from .disposal import (
    CONFIRM_THRESHOLD_BYTES,
    CONFIRM_THRESHOLD_FILES,
    CONFIRM_THRESHOLD_GROUPS,
    DisposalTaskManager,
    RestoreScopeError,
    TrashBusy,
    build_preview,
    build_restore_preview,
    default_trash_for,
    restore_target_groups,
    scan_restore_scope,
    validate_restore_scope,
    validate_trash_path,
)
from .gate import GateRejected, allowed_hosts_for, check_request, gate_error_response
from .report_snapshot import capabilities_for, snapshot_report
from .report_view import build_view
from .tasks import ScanTaskManager

STATIC_DIR = Path(__file__).parent / "static"
MAX_REPORT_BYTES = 256 * 1024 * 1024
KEEP_MODES = ("shortest", "newest")


class ScanPayload(BaseModel):
    root: str = Field(..., min_length=1, description="扫描根路径，如 F:\\")
    minSize: str = "1KB"
    noHash: bool = False
    contentOnly: bool = False
    maxDepth: int | None = None


class PreviewPayload(BaseModel):
    """预览请求：勾选的组 + 保留策略 + 隔离区。"""

    reportPath: str = Field(..., min_length=1)
    groupIds: list[int] | None = None
    keep: str = "shortest"
    trash: str = ""
    minSavings: str = "0"
    verifyContent: bool = True


class ApplyPayload(PreviewPayload):
    """执行请求：在预览的基础上要求 ``confirm`` 明确确认。"""

    confirm: bool = False


class RestorePayload(BaseModel):
    trash: str = Field(..., min_length=1)
    #: 报告级 / 组级还原的作用域。两者都省略时保持旧的整区还原语义
    #: （CLI 等价行为，现有脚本与测试仍可用）；Web 前端始终带 reportPath。
    #: min_length=1 防止空串被当成「未提供」而静默退化成整区还原。
    reportPath: str | None = Field(None, min_length=1)
    groupIds: list[int] | None = None
    onConflict: str = "skip"
    dryRun: bool = False


class EmptyPayload(BaseModel):
    trash: str = Field(..., min_length=1)
    purgeManifests: bool = False
    confirm: bool = False


class IgnorePayload(BaseModel):
    """加入忽略清单的目录（子树语义）。"""

    path: str = Field(..., min_length=1)


class GroupStatePayload(BaseModel):
    """手动标记某组为已忽略，或恢复为待处理。"""

    reportPath: str = Field(..., min_length=1)
    groupId: int
    state: str = "ignored"


def _validate_root(root: str) -> str:
    absolute = os.path.abspath(root)
    drive, _ = ntpath.splitdrive(absolute)
    if not drive or not drive.endswith(":") or not os.path.isdir(absolute):
        raise HTTPException(status_code=400, detail=f"根路径必须是存在的本地盘符路径: {root}")
    return absolute


def _validate_report_path(raw: str) -> Path:
    path = Path(os.path.abspath(raw))
    if path.suffix.lower() != ".json":
        raise HTTPException(status_code=400, detail="报告必须是 .json 文件")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"报告不存在: {path}")
    if path.stat().st_size > MAX_REPORT_BYTES:
        raise HTTPException(status_code=400, detail="报告超过 256MB，拒绝加载")
    return path


def _apply_options(payload: PreviewPayload) -> ApplyOptions:
    """把请求体转成 ApplyOptions，顺便校验参数。"""
    keep = payload.keep.lower()
    if keep not in KEEP_MODES:
        raise HTTPException(status_code=400, detail=f"保留策略必须是 {', '.join(KEEP_MODES)} 之一")
    try:
        min_savings = parse_size(payload.minSavings or "0")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"min-savings 无法解析: {exc}") from exc
    return ApplyOptions(
        trash_dir=payload.trash or "",
        keep_mode=keep,
        dry_run=True,
        assume_yes=True,
        min_savings=min_savings,
        verify_content=payload.verifyContent,
    )


def _resolve_trash(payload: PreviewPayload, document) -> str:
    trash = payload.trash.strip() or default_trash_for(document.root)
    try:
        return validate_trash_path(trash)
    except RestoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_fresh_report(report_path: Path, document) -> None:
    """清理前校验报告时效。

    过期报告里的路径可能已经被用户改动过，照着它移动文件等于按旧地图开车。
    查看与还原不受影响（还原用的是隔离区里的真实记录），所以只挡清理。
    """
    started_at = document.raw_scan.get("startedAt")
    snapshot = snapshot_report(
        report_path,
        scan_started_at=started_at if isinstance(started_at, str) else None,
        with_sha256=False,
    )
    if snapshot.freshness != FRESHNESS_FRESH:
        raise ContractError(
            ErrorCode.REPORT_EXPIRED,
            "这份扫描结果已超过 24 小时或时间无法确认，请重新扫描后再清理",
            current={"freshness": snapshot.freshness},
        )


def _snapshot_payload(report_path: Path, document) -> dict[str, object]:
    """报告指纹 + 时效 + 按钮可用性；指纹读不出来时只关闭清理入口。

    报告能加载就说明内容可用，指纹失败（正在被改写、无权限 stat）不该把
    整个结果页变成错误页 —— 用户仍然要能看到自己扫描出了什么。
    """
    started_at = document.raw_scan.get("startedAt")
    try:
        snapshot = snapshot_report(
            report_path,
            scan_started_at=started_at if isinstance(started_at, str) else None,
        )
    except ContractError as exc:
        reason = exc.code.value
    except OSError:
        reason = ErrorCode.REPORT_INVALID.value
    else:
        payload = snapshot.to_dict()
        payload["capabilities"] = capabilities_for(snapshot, partial=document.partial)
        return payload
    return {
        "fingerprint": None,
        "freshness": None,
        "ageSeconds": None,
        "capabilities": {
            "canView": True,
            "canPreview": False,
            "canApply": False,
            "canRestore": True,
            "canIgnore": True,
            "reason": reason,
            "freshness": None,
        },
    }


def create_app(
    manager: ScanTaskManager | None = None,
    disposal: DisposalTaskManager | None = None,
    ignore_path: Path | str | None = None,
    bind_host: str = "127.0.0.1",
) -> FastAPI:
    manager = manager or ScanTaskManager(Path.cwd() / "dupfind-reports")
    disposal = disposal or DisposalTaskManager()
    app = FastAPI(title="dupfind web", version=__version__, docs_url=None, redoc_url=None)
    app.state.manager = manager
    app.state.disposal = disposal
    app.state.ignore_path = Path(ignore_path) if ignore_path is not None else default_ignore_path()
    allowed_hosts = allowed_hosts_for(bind_host)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def _gate(request: Request, call_next):
        try:
            check_request(request.method, request.headers, allowed_hosts=allowed_hosts)
        except GateRejected as exc:
            return gate_error_response(exc)
        return await call_next(request)

    @app.exception_handler(GateRejected)
    def _gate_rejected(_: Request, exc: GateRejected) -> JSONResponse:
        return gate_error_response(exc)

    @app.exception_handler(ContractError)
    def _contract_error(_: Request, exc: ContractError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=exc.body)

    def _load_ignore() -> IgnoreList:
        try:
            return IgnoreList.load(app.state.ignore_path)
        except IgnoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/meta")
    def meta() -> dict[str, object]:
        return {
            "version": __version__,
            "volumes": manager.volumes(),
            "reportDir": str(manager.report_dir),
            "lastReport": manager.last_report(),
            "defaults": {"minSize": "1KB", "noHash": False, "contentOnly": False},
            "keepModes": list(KEEP_MODES),
            "confirmThreshold": {
                "files": CONFIRM_THRESHOLD_FILES,
                "bytes": CONFIRM_THRESHOLD_BYTES,
                "groups": CONFIRM_THRESHOLD_GROUPS,
            },
            "ignorePath": str(app.state.ignore_path),
            "lastDisposal": disposal.last().snapshot() if disposal.last() else None,
        }

    @app.post("/api/scan")
    def start_scan(payload: ScanPayload) -> dict[str, object]:
        root = _validate_root(payload.root)
        try:
            min_size = parse_size(payload.minSize)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"min-size 无法解析: {exc}") from exc
        if min_size < 0:
            raise HTTPException(status_code=400, detail="min-size 不能为负")
        if payload.maxDepth is not None and payload.maxDepth < 0:
            raise HTTPException(status_code=400, detail="max-depth 不能为负")
        task = manager.start(
            root=root,
            min_size=min_size,
            no_hash=payload.noHash,
            content_only=payload.contentOnly,
            max_depth=payload.maxDepth,
            ignore_dirs=_load_ignore().directories,
        )
        return task.snapshot()

    @app.get("/api/scan/{task_id}")
    def scan_state(task_id: str) -> dict[str, object]:
        task = manager.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return task.snapshot()

    @app.post("/api/scan/{task_id}/cancel")
    def cancel_scan(task_id: str) -> dict[str, object]:
        task = manager.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        cancelled = manager.cancel(task_id)
        return {"cancelled": cancelled, "task": task.snapshot()}

    @app.get("/api/report")
    def read_report(path: str = Query(..., min_length=1)) -> dict[str, object]:
        report_path = _validate_report_path(path)
        try:
            document = load_report(report_path)
        except ReportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        ignore = _load_ignore()
        state = load_effective_state(document)
        view = build_view(document, ignore=ignore, state=state)
        view["snapshot"] = _snapshot_payload(report_path, document)
        return view

    # --- 处置闭环 ---------------------------------------------------

    def _load_document(raw: str):
        report_path = _validate_report_path(raw)
        try:
            document = load_report(report_path)
        except ReportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return document

    def _prepare_options(payload: PreviewPayload, document) -> ApplyOptions:
        """统一的处置参数：忽略清单与「已处置组」跳过规则在这里注入。

        预览与执行必须用同一份 options，否则会出现「预览说 100 组、执行说
        80 组」的偏差。
        """
        options = _apply_options(payload)
        options.trash_dir = _resolve_trash(payload, document)
        options.ignore = _load_ignore()
        options.skip_group_ids = load_effective_state(
            document, trash=options.trash_dir
        ).skip_ids()
        return options

    @app.post("/api/apply/preview")
    def apply_preview(payload: PreviewPayload) -> dict[str, object]:
        """执行前预览：不写任何文件。"""
        document = _load_document(payload.reportPath)
        _require_fresh_report(Path(os.path.abspath(payload.reportPath)), document)
        options = _prepare_options(payload, document)
        try:
            preview = build_preview(document, options, payload.groupIds)
        except ExecutionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return preview.to_dict()

    @app.post("/api/apply")
    def apply_start(payload: ApplyPayload) -> dict[str, object]:
        document = _load_document(payload.reportPath)
        _require_fresh_report(Path(os.path.abspath(payload.reportPath)), document)
        options = _prepare_options(payload, document)
        options.verify_content = payload.verifyContent
        options.dry_run = False

        try:
            preview = build_preview(document, options, payload.groupIds)
        except ExecutionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if preview.fileCount == 0:
            raise HTTPException(status_code=400, detail="没有可处置的文件")
        # 规模超过阈值时必须显式确认 —— 与 CLI 的 DELETE 二次确认同等对待
        if preview.requiresConfirmation and not payload.confirm:
            raise HTTPException(
                status_code=409,
                detail=f"本次将移动 {preview.fileCount} 个文件、释放 {preview.freedText}，需要确认后再执行",
            )
        try:
            task = disposal.start_apply(document, options, payload.groupIds)
        except TrashBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return task.snapshot()

    @app.get("/api/disposal/{task_id}")
    def disposal_state(task_id: str) -> dict[str, object]:
        task = disposal.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return task.snapshot()

    @app.post("/api/disposal/{task_id}/cancel")
    def cancel_disposal(task_id: str) -> dict[str, object]:
        """停止 apply；在下一个组边界生效，不会把一组文件拆成两半。"""
        task = disposal.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"cancelled": disposal.cancel(task_id), "task": task.snapshot()}

    @app.get("/api/disposal")
    def disposal_last() -> dict[str, object]:
        task = disposal.last()
        if task is None:
            raise HTTPException(status_code=404, detail="还没有处置任务")
        return task.snapshot()

    @app.get("/api/restore/preview")
    def restore_preview(
        reportPath: str = Query(..., min_length=1),
        groupIds: list[int] | None = Query(None),
        trash: str | None = Query(None),
    ) -> dict[str, object]:
        """只读预览：不写文件、不拿隔离区锁。

        ``trash`` 可选：状态文件丢失时，manifest 回填需要一个实际隔离区；
        不传就只查默认隔离区。前端在常规路径会传当前报告的默认隔离区。
        """
        report_path = _validate_report_path(reportPath)
        try:
            document = load_report(report_path)
        except ReportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        state_trash: str | None = None
        if trash:
            try:
                state_trash = validate_trash_path(trash)
            except RestoreError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        state = load_effective_state(document, trash=state_trash)
        if not state.identity_ok:
            raise HTTPException(
                status_code=409,
                detail="报告已重新扫描，旧的处置记录不再适用；请重新加载报告后再操作",
            )
        try:
            return build_restore_preview(document, state, groupIds)
        except RestoreScopeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/restore")
    def restore_start(payload: RestorePayload) -> dict[str, object]:
        mode = payload.onConflict.lower()
        if mode not in CONFLICT_MODES:
            raise HTTPException(status_code=400, detail=f"--on-conflict 必须是 {', '.join(CONFLICT_MODES)} 之一")
        if payload.groupIds is not None and payload.reportPath is None:
            raise HTTPException(status_code=400, detail="按组还原必须同时指定 reportPath")
        if payload.reportPath is None and mode == "overwrite":
            # 无报告范围的整区覆盖过于危险：旧调用保留 skip/rename，不给 overwrite
            raise HTTPException(
                status_code=400,
                detail="整区还原不允许 overwrite；请指定 reportPath，或改用 CLI",
            )
        try:
            target = validate_trash_path(payload.trash)
        except RestoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 隔离区必须是目录：把任意存在的文件当 target 会让锁文件落在错误位置，
        # 也无法保证里面是 manifest 而不是用户资料。
        if not os.path.isdir(target):
            raise HTTPException(status_code=404, detail=f"隔离区不存在或不是目录: {target}")

        report_path: str | None = None
        group_ids: frozenset[int] | None = None
        if payload.reportPath is not None:
            report_path = str(_validate_report_path(payload.reportPath))
            try:
                document = load_report(report_path)
            except ReportError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            state = load_effective_state(document, trash=target)
            if not state.identity_ok:
                raise HTTPException(
                    status_code=409,
                    detail="报告已重新扫描，旧的处置记录不再适用；请重新加载报告后再操作",
                )
            if payload.groupIds is not None:
                eligible = {
                    group_id
                    for group_id, record in state.groups.items()
                    if record.state in ("handled", "partial")
                }
                for group_id in payload.groupIds:
                    if group_id not in eligible:
                        raise HTTPException(
                            status_code=409,
                            detail=f"第 {group_id} 组没有可还原的处置记录",
                        )
                try:
                    validate_restore_scope(document, target, payload.groupIds)
                except RestoreScopeError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                group_ids = frozenset(payload.groupIds)
            else:
                # 报告级：预览只统计状态里 handled/partial 的组，执行必须用
                # 同一集合，并剔除 src 与当前报告不一致（unsafe）的组，否则
                # 会连被忽略的组、预览明确排除的旧记录一起还原。
                targets = restore_target_groups(document, state, None)
                try:
                    unsafe = scan_restore_scope(document, target, targets)
                except RestoreScopeError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                safe = [group_id for group_id in targets if group_id not in unsafe]
                if not safe:
                    raise HTTPException(
                        status_code=409,
                        detail="没有可安全还原的处置记录（记录与当前报告不一致或已不存在）",
                    )
                group_ids = frozenset(safe)

        try:
            task = disposal.start_restore(
                target,
                RestoreOptions(
                    dry_run=payload.dryRun,
                    on_conflict=mode,
                    report=report_path,
                    group_ids=group_ids,
                ),
                report_path=report_path or "",
            )
        except TrashBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return task.snapshot()

    @app.post("/api/empty")
    def empty_start(payload: EmptyPayload) -> dict[str, object]:
        try:
            target = validate_trash_path(payload.trash)
        except RestoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not os.path.isdir(target):
            raise HTTPException(status_code=404, detail=f"隔离区不存在: {target}")
        # 清空是不可逆操作，必须显式确认
        if not payload.confirm:
            raise HTTPException(status_code=409, detail="清空隔离区不可恢复，需要确认后再执行")
        try:
            task = disposal.start_empty(
                target, EmptyOptions(dry_run=False, keep_manifests=not payload.purgeManifests)
            )
        except TrashBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return task.snapshot()

    # --- 忽略清单与处置状态 -----------------------------------------

    @app.get("/api/ignore")
    def read_ignore() -> dict[str, object]:
        return {"path": str(app.state.ignore_path), "directories": _load_ignore().directories}

    @app.post("/api/ignore")
    def add_ignore(payload: IgnorePayload) -> dict[str, object]:
        try:
            ignore = update_ignore(app.state.ignore_path, add=payload.path)
        except IgnoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"path": str(ignore.path), "directories": ignore.directories}

    @app.delete("/api/ignore")
    def remove_ignore(path: str = Query(..., min_length=1)) -> dict[str, object]:
        try:
            ignore = update_ignore(app.state.ignore_path, remove=path)
        except IgnoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"path": str(ignore.path), "directories": ignore.directories}

    @app.post("/api/report/state")
    def set_group_state(payload: GroupStatePayload) -> dict[str, object]:
        """手动把一组标为已忽略，或恢复为待处理。"""
        state = payload.state.strip().lower()
        if state not in ("ignored", "pending"):
            raise HTTPException(status_code=400, detail="状态必须是 ignored 或 pending")
        document = _load_document(payload.reportPath)
        if not any(group.id == payload.groupId for group in document.groups):
            raise HTTPException(status_code=404, detail=f"报告中不存在第 {payload.groupId} 组")
        try:
            ok = set_manual_group_state(
                document, payload.groupId, None if state == "pending" else state
            )
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"无法写入处置状态: {exc}") from exc
        if not ok:
            raise HTTPException(
                status_code=409,
                detail="报告已被重新扫描，旧状态不再适用；请重新加载报告后再操作",
            )
        return {"groupId": payload.groupId, "state": state}

    @app.post("/api/quit")
    def quit_app() -> dict[str, object]:
        """关闭本地服务。只有 loopback 客户端能到这里（门禁已挡住外部 Host/Origin）。"""
        shutdown = getattr(app.state, "shutdown", None)
        if shutdown is None:
            return {"stopping": False, "reason": "当前进程不支持自停"}
        threading.Timer(0.2, shutdown).start()
        return {"stopping": True}

    @app.get("/api/config")
    def read_config() -> dict[str, object]:
        """暴露当前工作目录的配置摘要，让前端能提示「哪些目录会被跳过」。"""
        try:
            config = load_config(None)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "source": str(config.source) if config.source else None,
            "anyLevelDirs": list(config.any_level_dirs),
            "systemDirs": list(config.system_dirs),
            "excludeExtensions": list(config.exclude_extensions),
        }

    return app
