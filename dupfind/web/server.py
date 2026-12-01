"""FastAPI 应用：单页静态资源 + 扫描/浏览/处置 API。"""

from __future__ import annotations

import ntpath
import os
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..apply import ApplyOptions, ExecutionError, RemovalSelectionError, build_plan
from ..contracts import (
    FRESHNESS_FRESH,
    PLAN_TOKEN_TTL_SECONDS,
    ContractError,
    ErrorCode,
    PlanToken,
    RestoreToken,
    TrashFingerprint,
)
from ..ignore import IgnoreError, IgnoreList, default_ignore_path, update_ignore
from ..protection import ProtectionPolicy
from ..report import ReportError, load_report
from ..report_state import load_effective_state, set_manual_group_state
from ..restore import CONFLICT_MODES, EmptyOptions, RestoreError, RestoreOptions, inspect_trash, trash_fingerprint
from ..trash import TrashError, drive_of
from ..units import format_size, parse_size
from .browse import BrowseError, browse
from .disposal import (
    CONFIRM_THRESHOLD_BYTES,
    CONFIRM_THRESHOLD_FILES,
    CONFIRM_THRESHOLD_GROUPS,
    DisposalTaskManager,
    RestoreScopeError,
    TrashBusy,
    build_empty_preview,
    build_preview,
    build_restore_preview,
    build_restore_token,
    default_trash_for,
    groups_missing_from_trash,
    recorded_trash,
    restore_target_groups,
    scan_restore_scope,
    trash_center,
    validate_restore_scope,
    validate_trash_path,
    verify_restore_token,
)
from .gate import (
    GateRejected,
    PreparedPlan,
    PreparedPlanStore,
    PreparedRestore,
    PreparedRestoreStore,
    allowed_hosts_for,
    check_request,
    gate_error_response,
)
from .plan import (
    MAX_BATCH_GROUPS,
    build_plan_token,
    current_protection_version,
    plan_from_token,
    plan_requires_confirmation,
)
from .report_index import DEFAULT_REPORT_LIMIT, MAX_REPORT_LIMIT, delete_report, list_reports
from .report_snapshot import ReportSnapshot, capabilities_for, load_report_snapshot, snapshot_report
from .report_view import build_view
from .reveal import RevealError, reveal
from .tasks import ScanTaskManager

STATIC_DIR = Path(__file__).parent / "static"
MAX_REPORT_BYTES = 256 * 1024 * 1024
KEEP_MODES = ("shortest", "newest")


class ScanPayload(BaseModel):
    root: str = Field(..., min_length=1, description="扫描根路径，如 F:\\")
    minSize: str = "1KB"
    noHash: bool = False
    #: 与前端默认选中的「按内容核对」一致（index.html 的 scanMode=thorough）。
    #: 前端每次都会显式发送该字段，这里的默认值只影响不带该字段的旧脚本。
    contentOnly: bool = True
    maxDepth: int | None = None


class PreviewItem(BaseModel):
    """一组处置选择：组号 + 可选显式 keeper（M4 逐组改选）。

    ``removePaths`` 是单文件操作：只移走这些路径所在的物理簇，其余副本保留。
    缺省表示按策略移走保留项之外的全部副本（整组处置）。给出时必须完整覆盖
    所选硬链接簇、不能包含保留项/受保护/隔离区副本，且至少留下一份。
    """

    groupId: int
    keepPath: str | None = None
    removePaths: list[str] | None = None


class PreviewPayload(BaseModel):
    """预览请求：勾选的组 + 保留策略 + 隔离区。

    ``items`` 是 M4 的逐组选择（可带 keeper）；``groupIds`` 是旧形状，
    仍然接受，二者同时给出时以 ``items`` 为准（否则两套选择会打架）。
    """

    reportPath: str = Field(..., min_length=1)
    groupIds: list[int] | None = None
    items: list[PreviewItem] | None = None
    keep: str = "shortest"
    trash: str = ""
    minSavings: str = "0"
    verifyContent: bool = True


class ApplyPayload(BaseModel):
    """执行请求：只认预览返回的计划令牌，不再接受报告/策略参数。

    执行端拿到 ``reportPath`` 自己重算计划，等于让「预览时看到的保留项」
    与「真正移动的文件」各算一遍；两次之间磁盘、忽略清单、报告都可能变。
    这里改成令牌 + 服务端预置上下文，执行端只验证、不推导。
    """

    planId: str | None = None
    planToken: dict | None = None
    confirm: bool = False


class RestorePayload(BaseModel):
    """执行还原：优先走预览签发的令牌。

    带 ``restoreToken`` 时只认令牌（锁内重算指纹与签名）。旧字段
    （reportPath/groupIds/onConflict/dryRun）仍可用，等价于 CLI 的
    ``restore <trash> [--report]``：保留给旧脚本，Web 前端不再走这条路。
    两者的区别是令牌路径会复核「预览之后隔离区/记录有没有变」，
    旧路径只在取锁前做一次范围校验、锁内再校验组归属。
    """

    trash: str = Field(..., min_length=1)
    reportPath: str | None = Field(None, min_length=1)
    groupIds: list[int] | None = None
    onConflict: str = "skip"
    dryRun: bool = False
    restoreId: str | None = None
    restoreToken: dict | None = None


class EmptyPayload(BaseModel):
    trash: str = Field(..., min_length=1)
    purgeManifests: bool = False
    confirm: bool = False
    #: 清空预览返回的隔离区指纹。给了就必须与锁内重算结果一致，
    #: 否则 ``trash_changed`` —— 预览之后别的窗口可能又移入了文件。
    fingerprint: dict | None = None


class IgnorePayload(BaseModel):
    """加入忽略清单的目录（子树语义）。"""

    path: str = Field(..., min_length=1)


class GroupStatePayload(BaseModel):
    """手动标记某组为已忽略，或恢复为待处理（契约 §13.2）。"""

    reportPath: str = Field(..., min_length=1)
    groupId: int
    state: str = "ignored"


#: 手动入口允许写入的目标状态。``handled``/``partial`` 不在其中：它们只能
#: 由处置结果或 manifest 产生，否则状态文件不再反映磁盘事实（契约 §13.2）。
MANUAL_STATES = ("ignored", "pending")


class RevealPayload(BaseModel):
    """在资源管理器中定位文件；路径必须属于该报告的结果。"""

    reportPath: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


def _validate_root(root: str) -> str:
    absolute = os.path.abspath(root)
    drive, _ = ntpath.splitdrive(absolute)
    if not drive or not drive.endswith(":") or not os.path.isdir(absolute):
        raise HTTPException(status_code=400, detail=f"根路径必须是存在的本地盘符路径: {root}")
    return absolute


def _validate_report_path(raw: str) -> Path:
    """校验报告路径；失败用契约错误码，前端才能按机器码给文案。

    §10 要求错误体固定为 ``{detail:{code,message,current}}``。这里原先抛
    字符串 detail，前端只能显示「请求失败（404）」，无法区分「报告不存在」
    与「格式非法」。
    """
    path = Path(os.path.abspath(raw))
    if path.suffix.lower() != ".json":
        raise ContractError(ErrorCode.REPORT_INVALID, "报告必须是 .json 文件", current=str(path))
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不存在: {path}", current=str(path)) from exc
    except OSError as exc:
        raise ContractError(ErrorCode.REPORT_INVALID, f"无法读取报告: {exc}", current=str(path)) from exc
    if not path.is_file():
        raise ContractError(ErrorCode.REPORT_MISSING, f"报告不是文件: {path}", current=str(path))
    if info.st_size > MAX_REPORT_BYTES:
        raise ContractError(ErrorCode.REPORT_INVALID, "报告超过 256MB，拒绝加载", current=str(path))
    return path


def _apply_options(payload: PreviewPayload) -> ApplyOptions:
    """把请求体转成 ApplyOptions，顺便校验参数。"""
    keep = payload.keep.lower()
    if keep not in KEEP_MODES:
        # 这是参数枚举非法，不是「keeper 选错」。invalid_keeper 在契约 §10 的
        # 语义是「用户选的 keeper 受保护/在隔离区/已变化」，且 §13.1 明确
        # 留给 M4 逐组改选；用在这里会让 M4 无码可用，前端动作也会错。
        raise ContractError(
            ErrorCode.CONFIG_INVALID,
            f"保留策略必须是 {', '.join(KEEP_MODES)} 之一",
            current={"keep": payload.keep},
        )
    try:
        min_savings = parse_size(payload.minSavings or "0")
    except ValueError as exc:
        raise ContractError(ErrorCode.CONFIG_INVALID, f"min-savings 无法解析: {exc}") from exc
    return ApplyOptions(
        trash_dir=payload.trash or "",
        keep_mode=keep,
        dry_run=True,
        assume_yes=True,
        min_savings=min_savings,
        verify_content=payload.verifyContent,
    )


def _document_trash(document) -> str:
    """这份报告使用的隔离区：报告记录优先，否则后端默认解析（含回退）。

    前端不再自己拼 ``<盘符>:\\_dupfind_trash``：标准用户扫 C 盘时盘符根不可写，
    后端会回退到同盘可写位置（``app_paths.resolve_default_trash``）。界面显示
    的路径、预览和实际写入必须是同一个，否则用户会看着 ``C:\\_dupfind_trash``
    却不知道文件进了用户目录。
    """
    recorded = recorded_trash(document)
    if recorded is not None:
        return recorded
    # 必须通过本模块的名字调用：测试用它把默认隔离区钉到临时目录。
    return default_trash_for(document.root)


def _resolve_trash(payload: PreviewPayload, document) -> str:
    trash = payload.trash.strip()
    if not trash:
        try:
            trash = _document_trash(document)
        except RestoreError as exc:
            # 「无法确定默认隔离区」不是路径参数写错，而是环境里找不到同盘
            # 可写位置；用 trash_invalid 让前端提示换目录，而不是 500。
            raise ContractError(
                ErrorCode.TRASH_INVALID,
                f"无法确定默认隔离区：{exc}",
                current={"root": document.root},
            ) from exc
    try:
        return validate_trash_path(trash)
    except RestoreError as exc:
        # 这里是「路径参数非法」（相对路径/非本地盘符），不是「目录不是合法
        # 隔离区」（marker/schema 不对）—— 后者才是 §10 的 trash_invalid。
        raise ContractError(ErrorCode.CONFIG_INVALID, str(exc), current={"trash": trash}) from exc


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


def _freshness_error(snapshot: ReportSnapshot) -> ContractError:
    return ContractError(
        ErrorCode.REPORT_EXPIRED,
        "这份扫描结果已超过 24 小时或时间无法确认，请重新扫描后再清理",
        current={"freshness": snapshot.freshness},
    )


def _require_fresh(snapshot: ReportSnapshot) -> None:
    if snapshot.freshness != FRESHNESS_FRESH:
        raise _freshness_error(snapshot)


def _require_same_report(expected, current) -> None:
    """预览时与执行时的报告指纹必须描述同一份内容。

    ``sha256`` 只在报告 ≤64MiB 时计算；两侧都为 ``None`` 时退化为
    ``size+mtimeNs+scanStartedAt`` 比较 —— 这挡不住「同大小同 mtime 的
    覆盖」，但报告超过 64MiB 时本就不是靠摘要兜底，而是靠执行前重新解析
    的这份内容与令牌里的路径逐条对齐（``plan_from_token``）。
    """
    if not expected.same_as(current):
        raise ContractError(
            ErrorCode.REPORT_CHANGED,
            "报告内容已变化（可能被重新扫描或覆盖），请重新预览",
            current=current.to_dict(),
        )


def _prepared_options(prepared: PreparedPlan, policy: ProtectionPolicy | None = None) -> ApplyOptions:
    """执行端只从预置上下文取选项，绝不回读请求体。

    ``skip_group_ids`` 显式留空：计划已经由令牌固定为「哪些组要动」，
    执行时再按当前状态跳过，会让「预览 N 组、执行 N-k 组」而不报错 ——
    处置状态的变化已由 ``_require_unchanged_scope`` 在取锁前拦成 409。

    ``policy`` 必须是执行端当前的保护策略：不给的话 ``_Executor._precheck``
    会回落到进程默认（无用户配置），用户配置的软保护在最后一公里失效。
    """
    options = ApplyOptions(
        trash_dir=prepared.trash_dir,
        keep_mode=prepared.keep_mode,
        dry_run=False,
        assume_yes=True,
        min_savings=prepared.min_savings,
        verify_content=prepared.verify_content,
        protection=policy,
    )
    if prepared.sample_size:
        options.sample_size = prepared.sample_size
    options.ignore = prepared.ignore  # type: ignore[assignment]
    options.skip_group_ids = frozenset()
    return options


#: 任务列表里的摘要字段。逐组 id 数组（handledGroupIds 等）在批量处置时
#: 可以上千项，列表一次返回 20 份会把响应撑大；需要它们时按 id 单独查。
TASK_SUMMARY_FIELDS = (
    "id",
    "kind",
    "state",
    "phase",
    "totalGroups",
    "processedGroups",
    "movedFiles",
    "movedText",
    "restoredFiles",
    "restoredText",
    "emptiedText",
    "failedFiles",
    "message",
    "error",
    "trash",
    "reportPath",
    "root",
    "durationMs",
    "startedAt",
    "finishedAt",
)


def _task_summary(task: dict[str, object]) -> dict[str, object]:
    return {key: task[key] for key in TASK_SUMMARY_FIELDS if key in task}


def _payload_matches(prepared: PreparedPlan, token: PlanToken) -> bool:
    """请求里的令牌必须与服务端保存的那一份逐字段相同。

    只比 ``digest`` 不够：digest 是公开算法，能访问 loopback 的调用方可以
    重算；真正授权执行的是「这份令牌就是预览时存下的那份」，所以比完整
    序列化结果。
    """
    if not isinstance(token, PlanToken):
        return False
    return token.to_dict() == prepared.token.to_dict()


def _restore_matches(prepared: PreparedRestore, token: RestoreToken) -> bool:
    """请求里的还原令牌必须与服务端保存的那一份逐字段相同。

    只比 ``digest`` 不够：digest 是公开算法，能访问 loopback 的调用方可以
    重算；真正授权执行的是「这份令牌就是预览时存下的那份」。
    """
    if not isinstance(token, RestoreToken):
        return False
    return token.to_dict() == prepared.token.to_dict()  # type: ignore[attr-defined]


def _issue_restore_token(
    store: PreparedRestoreStore,
    *,
    document,
    preview: dict,
    report_fingerprint,
    on_conflict: str,
    group_ids: list[int],
) -> tuple[RestoreToken | None, str | None]:
    """签发一份还原令牌，并把执行上下文登记进进程内存储。

    返回 ``(token, error)``。签发失败（截断、无 marker、跨隔离区、策略非法）
    只返回可读原因，不能把只读预览变成 5xx；同一份预览的第二份令牌同理。
    """
    try:
        token = build_restore_token(
            document,
            preview,
            on_conflict=on_conflict,
            group_ids=group_ids,
            report_fingerprint=report_fingerprint,
        )
    except ContractError as exc:
        return None, exc.message
    prepared = PreparedRestore(
        token=token,
        trash=preview["trashFingerprint"]["path"],
        report_path=str(document.path),
        on_conflict=on_conflict,
        group_ids=tuple(sorted(group_ids)),
        dry_run=False,
        # 以令牌 digest 作键：重复预览（含跨站 GET 触发的）覆盖同一条，
        # 而不是每次新增一条把别人的预览挤掉。同一份令牌本来就只该
        # 对应一个执行上下文。
        restore_id=token.digest,
    )
    store.put(prepared)
    return token, None


def _selection(payload: PreviewPayload) -> tuple[list[int] | None, dict[int, str], dict[int, tuple[str, ...]]]:
    """从请求里取出（组集合, 显式 keeper 映射, 逐组待移动路径）。

    ``items`` 优先于 ``groupIds``：两者同时给出时只认更明确的逐组选择，
    否则「组集合来自 items、keeper 来自 items」与「组集合来自 groupIds」会
    互相矛盾。``items`` 为空列表是合法选择（= 什么都不清理），必须与
    「没有提供」区分开 —— 后者表示按策略处理全部组。

    ``removePaths`` 缺省（或为 ``None``）表示整组处置；给出空列表视为显式
    「什么都不移」，交给 ``plan_group`` 拒绝（组内至少要保留一份）。
    """
    if payload.items is not None:
        group_ids = [item.groupId for item in payload.items]
        if len(set(group_ids)) != len(group_ids):
            raise ContractError(
                ErrorCode.CONFIG_INVALID,
                "items 中同一组不能出现多次",
                current={"groupIds": group_ids},
            )
        if len(group_ids) > MAX_BATCH_GROUPS:
            raise ContractError(
                ErrorCode.BATCH_LIMIT_EXCEEDED,
                f"一次最多处置 {MAX_BATCH_GROUPS} 组，请分批处理",
                current={"groups": len(group_ids), "limit": MAX_BATCH_GROUPS},
            )
        keep_paths = {item.groupId: item.keepPath for item in payload.items if item.keepPath}
        remove_paths = {
            item.groupId: tuple(item.removePaths)
            for item in payload.items
            if item.removePaths is not None
        }
        return group_ids, keep_paths, remove_paths
    if payload.groupIds is not None and len(payload.groupIds) > MAX_BATCH_GROUPS:
        raise ContractError(
            ErrorCode.BATCH_LIMIT_EXCEEDED,
            f"一次最多处置 {MAX_BATCH_GROUPS} 组，请分批处理",
            current={"groups": len(payload.groupIds), "limit": MAX_BATCH_GROUPS},
        )
    return payload.groupIds, {}, {}


def _ignore_key(path: str) -> str:
    """忽略清单目录的比较键：Windows 路径大小写不敏感，比较前归一化。"""
    return os.path.normcase(ntpath.normpath(str(path)))


def _require_unchanged_scope(
    document, prepared: PreparedPlan, token: PlanToken, ignore_path: Path
) -> None:
    """预览后忽略清单或处置状态变了，就必须重新预览。

    报告指纹只描述报告文件本身，挡不住「另一个标签页把某目录加入忽略」
    或「把某组标为已忽略」。这类变化会让令牌里的路径变成用户刚明确排除的
    文件，执行端若照旧计划移动，等于绕过了用户的最新决定。两条检查都
    fail-closed，且都在取锁之前。
    """
    try:
        current = IgnoreList.load(ignore_path)
    except IgnoreError as exc:
        raise ContractError(ErrorCode.CONFIG_INVALID, f"忽略清单无法读取：{exc}") from exc
    # 按 normcase+normpath 比较：Windows 路径大小写不敏感，用户把 E:\Games
    # 改写成 e:\games 不该被当成「清单变了」而强制重新预览。
    if frozenset(_ignore_key(path) for path in current.directories) != frozenset(
        _ignore_key(path) for path in prepared.ignore_dirs
    ):
        raise ContractError(
            ErrorCode.PLAN_CHANGED,
            "忽略清单在预览后发生了变化，请重新预览",
            current={"ignore": list(current.directories)},
        )
    state = load_effective_state(document, trash=prepared.trash_dir)
    # 只关心「预览时还没处置、现在却已处置/已忽略」的组。预览时本就跳过
    # 的组不在 items 里，因此直接与令牌里的 groupId 求交即可。
    handled = state.skip_ids() & frozenset(item.group_id for item in token.items)
    if handled:
        raise ContractError(
            ErrorCode.PLAN_CHANGED,
            "计划中的组在预览后已被处置或忽略，请重新预览",
            current={"groupIds": sorted(handled)},
        )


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
    app.state.plans = PreparedPlanStore()
    app.state.restores = PreparedRestoreStore()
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

    @app.exception_handler(RequestValidationError)
    def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        """请求体/查询参数形状不对也走契约错误体（§10）。

        FastAPI 默认返回 ``{"detail":[{loc,msg,type},...]}``，前端 ``api()``
        取不到 ``detail.message``，只能显示「请求失败（422）」。这里挑第一条
        错误转成 ``{code,message,current}``，其余字段放 ``current.errors``。
        """
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = ".".join(str(part) for part in first.get("loc", ()))
        message = first.get("msg") or "请求参数不合法"
        if loc:
            message = f"{loc}: {message}"
        error = ContractError(
            ErrorCode.CONFIG_INVALID,
            message,
            current={"errors": [{"loc": list(item.get("loc", ())), "msg": item.get("msg")} for item in errors]},
        )
        return JSONResponse(status_code=error.http_status, content=error.body)

    def _load_ignore() -> IgnoreList:
        try:
            return IgnoreList.load(app.state.ignore_path)
        except IgnoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _protection_policy() -> ProtectionPolicy:
        """本次请求生效的保护策略：扫描任务管理器里的同一份 Config。

        不每次 ``load_config(None)``：那样界面显示的规则与扫描/处置实际用的
        规则可能不同（M1 的「同一份 Config 快照」要求）。
        """
        return ProtectionPolicy.from_config(manager.config)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/meta")
    def meta() -> dict[str, object]:
        last_disposal = disposal.last()
        return {
            "version": __version__,
            "volumes": manager.volumes(),
            "reportDir": str(manager.report_dir),
            "lastReport": manager.last_report(),
            "defaults": {"minSize": "1KB", "noHash": False, "contentOnly": True},
            "keepModes": list(KEEP_MODES),
            "confirmThreshold": {
                "files": CONFIRM_THRESHOLD_FILES,
                "bytes": CONFIRM_THRESHOLD_BYTES,
                "groups": CONFIRM_THRESHOLD_GROUPS,
            },
            "ignorePath": str(app.state.ignore_path),
            "protection": _protection_policy().summary(),
            "lastDisposal": last_disposal.snapshot() if last_disposal else None,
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
            protection=_protection_policy(),
        )
        return task.snapshot()

    @app.get("/api/scan/{task_id}")
    def scan_state(task_id: str) -> dict[str, object]:
        task = manager.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        return task.snapshot()

    @app.get("/api/tasks")
    def read_tasks(limit: int = Query(20, ge=1, le=100)) -> dict[str, object]:
        """扫描与处置任务的只读快照，供页面刷新后接管仍在跑/刚结束的任务。

        两个任务管理器都只活在本进程内存里：重启后这里会是空列表，前端
        据此显示「没有正在进行的任务」，而不是假装还有一个进度条。
        列表只给摘要字段；要逐组结果请按 id 查 ``/api/disposal/{id}``。
        """
        return {
            "scan": [_task_summary(task) for task in manager.snapshots(limit)],
            "disposal": [_task_summary(task) for task in disposal.snapshots(limit)],
        }

    @app.get("/api/reports")
    def read_reports(limit: int = Query(DEFAULT_REPORT_LIMIT, ge=1, le=MAX_REPORT_LIMIT)) -> dict[str, object]:
        """``reportDir`` 下的报告历史，按修改时间倒序。

        每行只读报告的文件前缀（``scan`` 在顶层对象最前面）取出根目录、
        开始时间、耗时、组数、可节省与时效，不解析整份报告 —— 几万组的
        报告会让首屏变慢，而用户此刻只需要知道「哪几份结果还在、扫出了
        什么、还能不能清理」。处置摘要只读 ``<report>.state.json``，不扫
        隔离区。解析交给 ``/api/report``。
        """
        return list_reports(manager.report_dir, limit=limit)

    @app.delete("/api/reports")
    def remove_report(path: str = Query(..., min_length=1)) -> dict[str, object]:
        """删除一份报告文件（连同它自己的 ``.state.json``），不触碰隔离区。

        安全边界在 :func:`delete_report`：只允许删报告目录的直接子文件，
        拒绝 ``..``/跨盘/符号链接逃逸。删除后列表由前端重新拉取；这里返回
        删除结果供确认文案使用。
        """
        return delete_report(manager.report_dir, path)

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
        # 隔离区由后端决定，并随视图返回：报告记录优先，盘符根不可写时回退到
        # 同盘可写位置。视图判定、处置状态回填与前端后续的预览/还原/清空
        # 必须用同一个路径，否则「界面显示的隔离区」与「实际写入的位置」会分裂。
        try:
            view_trash = _document_trash(document)
            view_trash_error = None
        except RestoreError as exc:
            # 解析失败不能让整份结果打不开：视图仍可查看，只是不能清理；
            # 前端据 trash=null / trashError 禁用入口并给出原因。
            view_trash = None
            view_trash_error = str(exc)
        state = load_effective_state(document, trash=view_trash)
        view = build_view(
            document,
            ignore=ignore,
            state=state,
            policy=_protection_policy(),
            trash=view_trash,
        )
        view["trash"] = view_trash
        view["trashError"] = view_trash_error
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
        options.protection = _protection_policy()
        options.skip_group_ids = load_effective_state(
            document, trash=options.trash_dir
        ).skip_ids()
        return options

    @app.post("/api/apply/preview")
    def apply_preview(payload: PreviewPayload) -> dict[str, object]:
        """执行前预览：不写任何文件，同时冻结一份计划令牌。

        预览是唯一能生成计划的地方：报告内容、忽略清单、隔离区里的已处置
        状态都在这一刻定下来，并随令牌一起存进服务端。``/api/apply`` 只认
        这份令牌，不再接受「报告 + 策略」重新推导。
        """
        report_path = _validate_report_path(payload.reportPath)
        try:
            # 一次读盘同时得到内容与指纹：解析用的字节与 sha256 是同一份，
            # 不存在「解析到旧内容、摘要算新文件」的窗口。
            snapshot, document = load_report_snapshot(report_path)
        except ReportError as exc:
            raise ContractError(ErrorCode.REPORT_INVALID, f"报告格式非法：{exc}") from exc
        if document.partial:
            raise ContractError(
                ErrorCode.REPORT_PARTIAL,
                "这次扫描没有完成，只能查看结果，不能清理",
            )
        _require_fresh(snapshot)
        group_ids, keep_paths, remove_paths = _selection(payload)
        options = _prepare_options(payload, document)
        try:
            plan = build_plan(
                document, options, group_ids, keep_paths=keep_paths, remove_paths=remove_paths
            )
            preview = build_preview(document, options, group_ids, plan=plan)
        except RemovalSelectionError as exc:
            # 单文件操作的勾选不合法（组外路径 / 保留项 / 受保护 / 拆半硬链接 /
            # 整组全选）：这是请求级拒绝，不能当成「跳过该组」，否则用户勾了
            # 却没动会毫无提示。
            raise ContractError(
                ErrorCode.CONFIG_INVALID,
                str(exc),
                current={"removePaths": {str(k): list(v) for k, v in remove_paths.items()}},
            ) from exc
        except ExecutionError as exc:
            # build_plan 的拒绝原因都是「这份报告/参数不能处置」，
            # 用稳定机器码让前端按码给文案，而不是解析中文
            raise ContractError(ErrorCode.REPORT_INVALID, str(exc)) from exc
        body = preview.to_dict()
        body["planId"] = None
        body["planToken"] = None
        body["planExpiresInSeconds"] = PLAN_TOKEN_TTL_SECONDS
        if not plan.groups:
            # 没有可执行组时不签发令牌：空令牌不能构造，执行端也无事可做
            return body
        policy = _protection_policy()
        options.protection = policy
        token = build_plan_token(
            document,
            plan,
            report=snapshot.fingerprint,
            protection=current_protection_version(policy),
        )
        prepared = PreparedPlan(
            token=token,
            report_path=str(document.path),
            trash_dir=options.trash_dir,
            keep_mode=options.keep_mode,
            min_savings=options.min_savings,
            verify_content=options.verify_content,
            group_ids=tuple(sorted(group.group_id for group in plan.groups)),
            ignore_dirs=tuple(options.ignore.directories) if options.ignore is not None else (),
            ignore=options.ignore,
            sample_size=options.sample_size,
        )
        app.state.plans.put(prepared)
        body["planId"] = prepared.plan_id
        body["planToken"] = token.to_dict()
        return body

    @app.post("/api/apply")
    def apply_start(payload: ApplyPayload) -> dict[str, object]:
        """执行预览冻结的计划。

        校验顺序固定为「先便宜、后昂贵、全部在取锁/起线程之前」：
        令牌存在 → 令牌自洽 → 与预置上下文一致 → 报告未变 → 仍新鲜 →
        保护与忽略清单未变 → 计划能按令牌重建 → 规模确认。任何一步失败都
        保证磁盘零变化。
        """
        if not payload.planId or payload.planToken is None:
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                "请先预览并核对要移动的文件，再执行处置",
            )
        prepared = app.state.plans.get(payload.planId)
        if prepared is None:
            # 过期与被容量淘汰都走同一个码：契约里没有「计划不存在」，
            # 用户能做的也只有重新预览。
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                "预览已过期或已被新的预览替换，请重新预览",
            )
        try:
            token = PlanToken.from_dict(payload.planToken)
        except ContractError as exc:
            raise ContractError(ErrorCode.PLAN_CHANGED, f"计划令牌无效：{exc.message}") from exc
        if not _payload_matches(prepared, token):
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                "执行请求的计划与预览时保存的不一致，请重新预览",
            )
        try:
            snapshot, document = load_report_snapshot(prepared.report_path)
        except ContractError as exc:
            # 报告不存在/格式非法/正在改写都保留原码：它们各有独立文案与
            # 前端动作（选择其它结果 / 重新扫描 / 稍后重试），统一成
            # report_changed 会让用户重扫一份其实没变的报告。
            if exc.code in (ErrorCode.REPORT_MISSING, ErrorCode.REPORT_INVALID, ErrorCode.REPORT_CHANGING):
                raise
            raise ContractError(ErrorCode.REPORT_CHANGED, "报告无法读取，请重新预览") from exc
        except ReportError as exc:
            raise ContractError(ErrorCode.REPORT_INVALID, f"报告格式非法：{exc}") from exc
        _require_same_report(token.report, snapshot.fingerprint)
        _require_fresh(snapshot)
        if document.partial:
            raise ContractError(
                ErrorCode.REPORT_PARTIAL,
                "这次扫描没有完成，只能查看结果，不能清理",
            )
        policy = _protection_policy()
        protection = current_protection_version(policy)
        if not protection.same_as(token.protection):
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                "保护策略已变化，请重新预览",
                current=protection.to_dict(),
            )
        # 预览之后，别的标签页/第二个窗口可能改了忽略清单或处置了组。
        # 这些变化不会体现在报告指纹里，但会让令牌里的路径变成「用户刚
        # 明确排除的文件」—— 必须重新预览，绝不能照旧计划移动。
        _require_unchanged_scope(document, prepared, token, app.state.ignore_path)
        plan = plan_from_token(
            document, token, trash=prepared.trash_dir, ignore=prepared.ignore, policy=policy
        )
        if plan.group_count == 0:
            # 令牌至少 1 组、plan_from_token 要么 append 要么抛错，这里实际
            # 不可达；保留是为了不让未来改动悄悄产出空计划去执行
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                "这份计划没有可处置的文件，请重新选择要清理的组",
            )
        # 规模超过阈值时必须显式确认 —— 与 CLI 的 DELETE 二次确认同等对待
        if plan_requires_confirmation(plan) and not payload.confirm:
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                f"本次将移动 {plan.file_count} 个文件、释放 {format_size(plan.freed_bytes)}，需要确认后再执行",
                # 与「令牌过期/缺失」共用 preview_required，靠这个标记让前端
                # 区分「去预览」和「在预览弹窗里输入 DELETE」。
                current={"confirmRequired": True},
            )
        options = _prepared_options(prepared, policy)
        # 隔离区被占用时提前返回：这是「稍后再试」，不该让用户的预览作废。
        # 必须同时探测锁文件（is_busy），否则跨进程占用会在消耗计划之后才
        # 由 start_apply 报出来，用户被迫重新预览。
        try:
            busy = disposal.is_busy(prepared.trash_dir)
        except TrashError as exc:
            # 隔离区不可用（无权限/盘符无效/父目录建不了）不是「稍后再试」：
            # 报 trash_invalid 让用户换目录，而不是等一个永远不会结束的任务。
            raise ContractError(ErrorCode.TRASH_INVALID, str(exc), current={"trash": prepared.trash_dir}) from exc
        if busy:
            raise ContractError(
                ErrorCode.TRASH_BUSY,
                f"该隔离区已有任务在执行，请等它结束后再试：{prepared.trash_dir}",
            )
        # 所有校验都通过后才原子占用计划：缺 confirm 之类的失败不能让用户
        # 被迫重新预览；并发双击则只有一个请求能拿到这份计划。
        if app.state.plans.claim(prepared.plan_id) is None:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                "这份计划已被执行或已过期，请重新预览",
            )
        try:
            task = disposal.start_apply(document, options, None, plan=plan)
        except TrashBusy as exc:
            # 跨进程抢锁失败（CLI 或第二个实例）同样是「稍后再试」：计划放回去。
            # 用 restore 而非 put：回存不能重置 TTL，否则快过期的计划凭空续命。
            app.state.plans.restore(prepared)
            raise ContractError(ErrorCode.TRASH_BUSY, str(exc)) from exc
        except OSError as exc:
            # 盘符不存在 / 父目录建不了 / 无权限：TrashLock.acquire 会在
            # 起线程前抛 OSError。这是「换一个隔离区」而不是「稍后再试」，
            # 必须走契约错误体，不能让 FastAPI 兜成 500。
            app.state.plans.restore(prepared)
            raise ContractError(
                ErrorCode.TRASH_INVALID,
                f"隔离区不可用：{exc}",
                current={"trash": prepared.trash_dir},
            ) from exc
        except BaseException:
            # 起线程前的意外失败：计划已在 claim 时被消耗，必须放回去，
            # 否则用户被迫重新预览。
            app.state.plans.restore(prepared)
            raise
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
        onConflict: str = Query("skip"),
    ) -> dict[str, object]:
        """只读预览：不写文件、不拿隔离区锁。

        ``trash`` 可选：状态文件丢失时，manifest 回填需要一个实际隔离区；
        不传就只查默认隔离区。前端在常规路径会传当前报告的默认隔离区。

        预览同时签发 ``RestoreToken``：执行端只认它，锁内重算隔离区指纹与
        manifest 签名比对。预览不完整（截断/指纹不可得）时 ``restoreToken``
        为 ``null``，并给出 ``restoreTokenError`` 说明原因。

        令牌只绑定 ``groupIds - unsafeGroupIds``：unsafe 组照签会让执行端
        的组归属复核整批失败，而前端本来就会把它们排除。默认 ``skip`` 预览
        遇到冲突文件时，响应额外带 ``restoreTokens.rename``（同一次预览签发
        的另一份令牌）；前端切换「保留两者」直接用它执行，不需要二次预览。
        """
        mode = onConflict.lower()
        if mode not in CONFLICT_MODES:
            raise ContractError(
                ErrorCode.CONFIG_INVALID,
                f"冲突策略必须是 {', '.join(CONFLICT_MODES)} 之一",
                current={"onConflict": onConflict},
            )
        report_path = _validate_report_path(reportPath)
        try:
            snapshot, document = load_report_snapshot(report_path)
        except ReportError as exc:
            raise ContractError(ErrorCode.REPORT_INVALID, f"报告格式非法：{exc}") from exc
        state_trash: str | None = None
        if trash:
            try:
                state_trash = validate_trash_path(trash)
            except RestoreError as exc:
                raise ContractError(ErrorCode.CONFIG_INVALID, str(exc)) from exc
        else:
            # 未指定隔离区时也必须用后端解析的默认（含盘符根不可写的回退）。
            # 否则状态回填会去读 <盘符>:\\_dupfind_trash，而实际写入的是回退
            # 位置，页面就会把已处置的组重新显示成「待处理」。
            try:
                state_trash = _document_trash(document)
            except RestoreError:
                # 只读预览：拿不到默认隔离区时仍可展示状态文件里的记录。
                state_trash = None
        state = load_effective_state(document, trash=state_trash)
        if not state.identity_ok:
            # 旧行为保留（409 + 字符串 detail）：前端 api() 两种形状都认，
            # 但旧脚本/既有用例按字符串读取，不必为统一形状改动它们。
            raise HTTPException(
                status_code=409,
                detail="报告已重新扫描，旧的处置记录不再适用；请重新加载报告后再操作",
            )
        try:
            preview = build_restore_preview(document, state, groupIds)
        except RestoreScopeError as exc:
            raise ContractError(ErrorCode.CONFIG_INVALID, str(exc)) from exc
        # 令牌只覆盖可安全执行的组：unsafe 组仍要在预览里显示，但不能签进
        # 令牌 —— 执行端会重新校验组归属，把它们带上只会让整批 409。
        unsafe_ids = set(preview.get("unsafeGroupIds") or [])
        safe_ids = [group_id for group_id in preview["groupIds"] if group_id not in unsafe_ids]
        variants: dict[str, RestoreToken] = {}
        error: str | None = None
        if preview["groupIds"]:
            if not safe_ids:
                error = "选中的组都与当前结果不一致，没有可安全还原的组；请重新加载报告后再试"
            else:
                token, error = _issue_restore_token(
                    app.state.restores,
                    document=document,
                    preview=preview,
                    report_fingerprint=snapshot.fingerprint,
                    on_conflict=mode,
                    group_ids=safe_ids,
                )
                if token is not None:
                    variants[mode] = token
                    # 同一份预览再附一份「保留两者」令牌：弹窗里切换冲突
                    # 策略时直接用它执行，不必二次预览，预览数字与执行令牌
                    # 同源。没有冲突文件时不签，避免白白多占一条存储。
                    conflicts = any(
                        int(bucket.get("conflicts") or 0) > 0
                        for bucket in preview["trashes"]
                    )
                    if mode == "skip" and conflicts:
                        rename_token, _ = _issue_restore_token(
                            app.state.restores,
                            document=document,
                            preview=preview,
                            report_fingerprint=snapshot.fingerprint,
                            on_conflict="rename",
                            group_ids=safe_ids,
                        )
                        if rename_token is not None:
                            variants["rename"] = rename_token
        primary = variants.get(mode)
        if primary is not None:
            preview["restoreId"] = primary.digest
            preview["restoreToken"] = primary.to_dict()
        else:
            # 保持旧响应形状：未签发令牌时没有 restoreId 字段。
            preview["restoreToken"] = None
        if variants:
            preview["restoreTokens"] = {
                key: value.to_dict() for key, value in variants.items()
            }
        preview["restoreTokenError"] = error
        preview["restoreExpiresInSeconds"] = PLAN_TOKEN_TTL_SECONDS
        return preview

    @app.post("/api/restore")
    def restore_start(payload: RestorePayload) -> dict[str, object]:
        """执行还原：优先走预览令牌，锁内复核后再动文件。

        令牌路径（新前端）：``restoreToken`` + 可选 ``restoreId``。校验顺序
        「先便宜、后昂贵、全部在取锁之前」，真正的指纹/签名重算放在
        ``start_restore`` 的 ``before_run`` 里（已持锁、尚未移动任何文件）。

        无令牌路径保留给旧脚本与 CLI 等价调用：仍做报告/组/范围校验，并在
        锁内重跑一次组归属校验 —— 预览与取锁之间的窗口不能成为绕过点。
        """
        if payload.restoreToken is not None:
            return _start_token_restore(payload)
        return _start_legacy_restore(payload)

    def _start_token_restore(payload: RestorePayload) -> dict[str, object]:
        try:
            token = RestoreToken.from_dict(payload.restoreToken)
        except ContractError as exc:
            raise ContractError(ErrorCode.RESTORE_CHANGED, f"还原令牌无效：{exc.message}") from exc
        # 与 /api/apply 同一套顺序：先便宜的校验、再 claim（原子作废）、最后起线程。
        # get 不删除令牌，所以篡改/报告变化等失败不会消耗用户的预览。
        prepared = app.state.restores.get(payload.restoreId or token.digest)
        if prepared is None or not _restore_matches(prepared, token):
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                "还原预览已过期或不存在，请重新预览",
            )
        target = validate_trash_path(prepared.trash)
        if not os.path.isdir(target):
            raise ContractError(ErrorCode.TRASH_INVALID, f"隔离区不存在或不是目录: {target}")
        report_path = prepared.report_path
        document = _load_document(report_path)
        snapshot, _ = load_report_snapshot(report_path)
        _require_same_report(token.report, snapshot.fingerprint)
        # 契约 §14 第 22 条：隔离区必须与扫描根同盘。伪造报告可以把
        # scan.root 挪到别的盘，让跨卷「还原」变成复制+删除；执行层必须
        # 自己再查一次，不能只信预览。
        if drive_of(document.root) != drive_of(target):
            raise ContractError(
                ErrorCode.TRASH_INVALID,
                "隔离区必须与扫描根同盘",
                current={"root": document.root, "trash": target},
            )
        group_ids = frozenset(token.effective_group_ids)
        # 契约 §6.2 第 2 条：执行请求的 groupIds 必须与令牌完全一致。
        # 不核对的话，前端多选/旧脚本传错组也会按令牌静默执行。
        if payload.groupIds is not None and frozenset(payload.groupIds) != group_ids:
            raise ContractError(
                ErrorCode.RESTORE_CHANGED,
                "执行请求的组与预览令牌不一致，请重新预览",
                current={"groupIds": sorted(group_ids)},
            )
        options = RestoreOptions(
            dry_run=prepared.dry_run,
            on_conflict=token.on_conflict,
            report=report_path,
            group_ids=group_ids,
        )
        report_key = os.path.normcase(os.path.abspath(report_path))

        def before_run() -> None:
            # 锁内复核：预览与取锁之间，另一个窗口可能清空/还原了隔离区，
            # 或报告被重新扫描。任一项变化都必须停手，磁盘零变化。
            verify_restore_token(
                token, trash=target, report_key=report_key, group_ids=list(group_ids)
            )
            try:
                validate_restore_scope(document, target, sorted(group_ids))
            except RestoreScopeError as exc:
                raise ContractError(ErrorCode.RESTORE_CHANGED, str(exc)) from exc

        # 所有取锁前的校验都通过了才原子占用令牌：并发双击只有一个能起任务，
        # 校验失败（令牌过期、报告变化、隔离区不合法）不消耗用户的预览。
        if app.state.restores.claim(prepared.restore_id) is None:
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                "还原预览已被使用或已过期，请重新预览",
            )
        try:
            task = disposal.start_restore(
                target, options, report_path=report_path, before_run=before_run
            )
        except TrashBusy as exc:
            # 跨进程抢锁失败：回存令牌（不续期），用户稍后可直接重试。
            app.state.restores.restore(prepared)
            raise ContractError(ErrorCode.TRASH_BUSY, str(exc)) from exc
        except ContractError:
            app.state.restores.restore(prepared)
            raise
        except RestoreError as exc:
            app.state.restores.restore(prepared)
            raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc
        except BaseException:
            app.state.restores.restore(prepared)
            raise
        return task.snapshot()

    def _start_legacy_restore(payload: RestorePayload) -> dict[str, object]:
        """无令牌路径：保留给旧脚本与 CLI 等价调用，状态码与消息保持原样。"""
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
        document = None
        if payload.reportPath is not None:
            report_path = str(_validate_report_path(payload.reportPath))
            try:
                document = load_report(report_path)
            except ReportError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            # 与令牌路径同一约束：报告扫描根与隔离区必须同盘（契约 §14 第 22 条）。
            if drive_of(document.root) != drive_of(target):
                raise HTTPException(status_code=422, detail="隔离区必须与扫描根同盘")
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

        before_run = None
        if document is not None and group_ids:
            captured_document = document
            captured_groups = sorted(group_ids)
            captured_trash = target

            def before_run() -> None:
                # 预览与取锁之间报告可能被重扫：锁内再校验一次组归属。
                try:
                    validate_restore_scope(captured_document, captured_trash, captured_groups)
                except RestoreScopeError as exc:
                    raise ContractError(ErrorCode.RESTORE_CHANGED, str(exc)) from exc
                # 选中的组必须都在这个隔离区里有记录。旧脚本可以传任意
                # groupIds；不查的话 run_restore 只还原本区里找到的组，
                # 其余组静默留在别的隔离区，任务却报「还原完成」。
                missing = groups_missing_from_trash(
                    captured_document, captured_trash, captured_groups
                )
                if missing:
                    raise ContractError(
                        ErrorCode.RESTORE_CHANGED,
                        f"第 {'、'.join(str(item) for item in missing)} 组的还原记录不在所选隔离区；"
                        "请分批还原或使用 CLI",
                        current={"groupIds": missing, "trash": captured_trash},
                    )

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
                before_run=before_run,
            )
        except TrashBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ContractError:
            raise
        return task.snapshot()

    @app.get("/api/trash")
    def read_trash(
        trash: str | None = Query(None),
        reportPath: str | None = Query(None),
    ) -> dict[str, object]:
        """隔离区中心：汇总三数 + 逻辑批次 + 指纹（纯 GET，无副作用）。"""
        try:
            return trash_center(trash, report_path=reportPath)
        except RestoreError as exc:
            raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc

    @app.get("/api/empty/preview")
    def empty_preview(
        trash: str = Query(..., min_length=1),
        keepManifests: bool = Query(True),
    ) -> dict[str, object]:
        """清空预览：文件数、可释放、批次、未登记文件与指纹（只读）。"""
        try:
            return build_empty_preview(trash, keep_manifests=keepManifests)
        except RestoreError as exc:
            raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc

    @app.post("/api/empty")
    def empty_start(payload: EmptyPayload) -> dict[str, object]:
        try:
            target = validate_trash_path(payload.trash)
        except RestoreError as exc:
            raise ContractError(ErrorCode.CONFIG_INVALID, str(exc)) from exc
        if not os.path.isdir(target):
            raise ContractError(ErrorCode.TRASH_INVALID, f"隔离区不存在: {target}")
        # 清空是不可逆操作，必须显式确认
        if not payload.confirm:
            raise ContractError(
                ErrorCode.PREVIEW_REQUIRED,
                "清空隔离区不可恢复，需要确认后再执行",
            )
        expected: TrashFingerprint | None = None
        if payload.fingerprint is not None:
            try:
                expected = TrashFingerprint.from_dict(payload.fingerprint)
            except ContractError as exc:
                raise ContractError(ErrorCode.CONFIG_INVALID, f"清空指纹无效：{exc.message}") from exc
            if expected.truncated:
                raise ContractError(
                    ErrorCode.TRASH_INVALID,
                    "隔离区枚举被截断，无法安全清空；请用 CLI 分批处理",
                )

        def before_run() -> None:
            # 锁内复核：预览之后另一个窗口可能又移入/还原了文件，
            # 用户看到的数字与实际删除集合必须一致。清空用完整 same_as
            # （契约 §6.2 第 3 条）：清空删的是整个隔离区，任何批次变化都算变。
            if expected is None:
                return
            try:
                current = trash_fingerprint(
                    inspect_trash(target), keep_manifests=not payload.purgeManifests
                )
            except RestoreError as exc:
                raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc
            if not expected.same_as(current):
                raise ContractError(
                    ErrorCode.TRASH_CHANGED,
                    "隔离区在预览后发生了变化，请重新预览再清空",
                    current=current.to_dict(),
                )

        try:
            task = disposal.start_empty(
                target,
                EmptyOptions(dry_run=False, keep_manifests=not payload.purgeManifests),
                before_run=before_run if expected is not None else None,
            )
        except TrashBusy as exc:
            raise ContractError(ErrorCode.TRASH_BUSY, str(exc)) from exc
        except ContractError:
            raise
        except RestoreError as exc:
            raise ContractError(ErrorCode.TRASH_INVALID, str(exc)) from exc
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
        """手动把一组标为已忽略，或恢复为待处理（契约 §13.2）。

        只接受两个目标值：``ignored``（忽略此组）与 ``pending``（恢复为待
        处理，写墓碑压制 manifest 回填）。``handled``/``partial`` 只能由处置
        结果或 manifest 产生 —— 手动写入会让一组「看起来已处置」而文件从未
        移动，因此一律 ``state_invalid``。

        这个端点只写 ``<report>.state.json``：不移动文件、不签发令牌，也不
        检查 24h 时效；后续真正处置/还原仍各自受时效与令牌约束。
        """
        state = payload.state.strip().lower()
        if state not in MANUAL_STATES:
            raise ContractError(
                ErrorCode.STATE_INVALID,
                f"手动状态只能是 {' 或 '.join(MANUAL_STATES)}，不能写 {payload.state}",
                current={"state": payload.state, "allowed": list(MANUAL_STATES)},
            )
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

    @app.post("/api/reveal")
    def reveal_file(payload: RevealPayload) -> dict[str, object]:
        """在资源管理器中定位结果里的文件（只 ``explorer /select``，不启动文件）。"""
        document = _load_document(payload.reportPath)
        try:
            target = reveal(document, payload.path)
        except RevealError as exc:
            raise ContractError(ErrorCode.REPORT_INVALID, str(exc), current={"path": payload.path}) from exc
        return {"revealed": True, "path": target}

    @app.get("/api/browse")
    def browse_directories(path: str | None = Query(None)) -> dict[str, object]:
        """文件夹选择器：只列子目录，标注「默认会跳过」，不跟随重解析点。"""
        try:
            return browse(path, policy=_protection_policy())
        except BrowseError as exc:
            raise ContractError(ErrorCode.CONFIG_INVALID, str(exc), current={"path": path}) from exc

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
        """暴露扫描任务管理器缓存的同一份配置，让前端能提示「哪些目录会被跳过」。

        不 ``load_config(None)`` 重读：界面显示的规则必须与扫描实际用的那份
        一致，否则「界面说跳过、扫描却收进来」会让用户对结果失去信任。
        """
        config = manager.config
        return {
            "source": str(config.source) if config.source else None,
            "anyLevelDirs": list(config.any_level_dirs),
            "systemDirs": list(config.system_dirs),
            "excludeExtensions": list(config.exclude_extensions),
            "protection": _protection_policy().summary(),
        }

    return app
