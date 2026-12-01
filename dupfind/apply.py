"""apply 命令：把报告中的确认重复文件批量移入 trash（默认 dry-run）。

处置以**物理簇**为单位：同一簇内的路径互为硬链接、只占一份空间，因此要么
整簇保留，要么整簇移走，绝不能只移动其中一部分。
"""

from __future__ import annotations

import ntpath
import os
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .console import say
from .ignore import IgnoreList
from .judgement import PathJudgement
from .protection import ProtectionPolicy, default_policy, protected_reason
from .report import ReportDocument, ReportFile, ReportGroup
from .report_filter import cluster_files, cluster_occupancy, effective_group
from .report_state import record_apply_result
from .safety import DEFAULT_SAMPLE_SIZE, CanonicalCache, canonical, content_matches
from .trash import Manifest, TargetPlan, TrashError, TrashManager, validate_source_path
from .units import format_size
from .win32 import long_path, move_file

KEEP_MODES = ("shortest", "newest", "ask")
MTIME_TOLERANCE = 2.0


@dataclass(slots=True)
class ApplyOptions:
    trash_dir: str
    page_size: int = 10
    keep_mode: str = "ask"
    dry_run: bool = True
    assume_yes: bool = False
    min_savings: int = 0
    verify_content: bool = True
    sample_size: int = DEFAULT_SAMPLE_SIZE
    #: 用户忽略的目录；其中的文件不参与规划与执行（视图与处置共用同一规则）
    ignore: IgnoreList | None = None
    #: 已处置 / 已忽略的组，直接跳过，避免重复扫描已不存在的文件
    skip_group_ids: frozenset[int] = frozenset()
    #: 生效的保护策略（内置软保护 + 用户配置）；None 用进程默认
    protection: ProtectionPolicy | None = None
    #: 逐组显式保留项（M4）：groupId -> 保留文件路径。必须属于报告里的完整
    #: 物理簇，且仍要通过全部安全判定，否则该组被跳过并给出原因。
    keep_paths: dict[int, str] = field(default_factory=dict)


@dataclass(slots=True)
class ApplyStats:
    handled_groups: int = 0
    moved_files: int = 0
    moved_bytes: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    #: 预检时发现已不在原处的文件（多半是之前处置过、重试时又被计划）
    missing_files: int = 0
    refused_groups: int = 0
    #: 逐组结果 ``{groupId: (state, moved_files, moved_bytes)}``，state 为
    #: ``handled``（全部成功）或 ``partial``（有跳过/失败）。供状态文件记录。
    group_results: dict[int, tuple[str, int, int]] = field(default_factory=dict)
    #: 已走到收尾的组（含 0 移动），用于计算取消后还剩哪些组
    processed_group_ids: list[int] = field(default_factory=list)
    #: 本次写出的 manifest（没有实际移动时为 None）
    manifest_path: str | None = None
    #: 用户在组边界处停止
    cancelled: bool = False


@dataclass(slots=True)
class PlannedGroup:
    """一个组已确定下来的处置方案（保留簇 + 待移簇）。

    ``complete`` 表示「保留项之外的可处置簇是否全部移走」。逐文件勾选（只移
    走组内一部分副本）时为 ``False``：执行后该组仍有重复，状态必须停在
    ``partial``，否则会被 ``skip_ids`` 跳过，用户再也清理不了剩下的副本。
    """

    group_id: int
    keep: list[ReportFile]
    removals: list[list[ReportFile]]
    freed_bytes: int
    complete: bool = True

    @property
    def files_to_move(self) -> int:
        return sum(len(cluster) for cluster in self.removals)


@dataclass(slots=True)
class DisposalPlan:
    """一次批量处置的完整计划，供 CLI 之外的调用方（Web）预览与执行。

    ``skipped`` 里记录被拒绝的组与原因 —— 预览界面必须把这些展示出来，
    否则用户会以为「勾了 N 组就处理了 N 组」。
    """

    mode: str = "shortest"
    groups: list[PlannedGroup] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)

    @property
    def group_count(self) -> int:
        return len(self.groups)

    @property
    def file_count(self) -> int:
        return sum(group.files_to_move for group in self.groups)

    @property
    def freed_bytes(self) -> int:
        return sum(group.freed_bytes for group in self.groups)


class ExecutionError(RuntimeError):
    pass


class RemovalSelectionError(ValueError):
    """用户逐文件勾选的待移动集合不合法。

    这是**请求级**拒绝（Web 层映射成 422 ``config_invalid``），不是「跳过这一
    组」：勾选了组外文件、保留项或受保护文件，说明调用方的选择与报告/保护
    规则不一致，继续执行只会移走用户没看清的东西。
    """


# ---------------------------------------------------------------------------
# 物理簇与保留策略
# ---------------------------------------------------------------------------


def _identity(file: ReportFile) -> str:
    """同一物理文件的键；报告里没有 fileId 时退回路径。"""
    return file.file_id or ntpath.normcase(file.path)


def physical_clusters(group: ReportGroup) -> list[list[ReportFile]]:
    """把组内文件按物理身份聚簇，跳过不稳定文件。"""
    return cluster_files(group.files)


def _cluster_occupancy(cluster: list[ReportFile], fallback: int = 0) -> int:
    """一簇硬链接的实际占用：只算一份，取成员中最大者。

    报告缺少 ``sizeOnDisk`` 时退回组内逻辑大小，避免把可节省空间算成 0。
    """
    return cluster_occupancy(cluster, fallback)


def _normalized_key(file: ReportFile) -> tuple[int, int, str, str]:
    name = file.normalized_name or ntpath.basename(file.path)
    base = ntpath.basename(file.path)
    return (len(name), len(base), base.lower(), file.path.lower())


def choose_keep(files: list[ReportFile], mode: str) -> ReportFile:
    """在单个文件列表中按策略选出保留项。"""
    if mode == "newest":
        return max(files, key=lambda item: (item.mtime or 0.0, item.path))
    return min(files, key=_normalized_key)


def choose_keep_cluster(clusters: list[list[ReportFile]], mode: str) -> list[ReportFile]:
    """按策略选出保留的物理簇。

    ``shortest`` 选「含最短名称路径」的簇，``newest`` 选「mtime 最新」的簇。
    整簇保留，因此簇内所有硬链接路径都还在。
    """
    if mode == "newest":
        return max(clusters, key=lambda cluster: max((item.mtime or 0.0) for item in cluster))
    return min(clusters, key=lambda cluster: min(_normalized_key(item) for item in cluster))


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


#: 预检发现文件已不在原处时的固定原因；调用方据此区分「已经处置过的
#: 旧副本」和「内容不符/受保护」这类真正阻止移动的问题
MISSING_PROBLEM = "文件不存在或不是普通文件"


def _validate_live_file(group: ReportGroup, item: ReportFile) -> str | None:
    if not os.path.isfile(long_path(item.path)):
        return MISSING_PROBLEM
    try:
        info = os.stat(long_path(item.path))
    except PermissionError:
        return "权限拒绝"
    except OSError as exc:
        return f"无法访问: {exc}"
    if int(info.st_size) != group.size:
        return f"大小已变化（{format_size(int(info.st_size))}）"
    if item.mtime is not None and abs(float(info.st_mtime) - item.mtime) > MTIME_TOLERANCE:
        return "修改时间已变化"
    return None


def _is_protected_cluster(
    cluster: list[ReportFile],
    cache: CanonicalCache | None = None,
    policy: ProtectionPolicy | None = None,
    judgement: PathJudgement | None = None,
) -> bool:
    if judgement is not None:
        return any(judgement.protected_reason(item.path) is not None for item in cluster)
    return any(protected_reason(item.path, cache, policy) is not None for item in cluster)


def _is_reference_cluster(
    cluster: list[ReportFile],
    cache: CanonicalCache | None = None,
    policy: ProtectionPolicy | None = None,
    judgement: PathJudgement | None = None,
) -> bool:
    """簇内是否有文件位于基准目录。

    基准目录不是保护：它不阻止清理别处的副本，但这一簇必须保留。与保护簇
    一样，簇内任一成员命中即整簇算基准（硬链接整簇保留或整簇移走）。
    """
    if judgement is not None:
        return any(judgement.reference_reason(item.path) is not None for item in cluster)
    active = policy if policy is not None else default_policy()
    return any(active.reference_reason(item.path, cache) is not None for item in cluster)


def _is_in_trash(path: str, trash: str | None, cache: CanonicalCache | None = None) -> bool:
    """文件是否已经躺在隔离区里（按规约后的真实路径判断）。"""
    if not trash:
        return False
    try:
        # 隔离区目录本身可能是 junction，且可能带尾分隔符 —— 用
        # canonical_directory 完整解析，否则 commonpath 比较会失配，
        # 把「已在隔离区」的副本当成普通文件，甚至选为保留项
        trash_key = cache.canonical_directory(trash) if cache is not None else canonical(trash)
        path_key = cache.canonical(path) if cache is not None else canonical(path)
        return ntpath.commonpath([path_key, trash_key]) == trash_key
    except ValueError:
        return False


def _trash_cluster(
    cluster: list[ReportFile],
    trash: str | None,
    cache: CanonicalCache | None = None,
    judgement: PathJudgement | None = None,
) -> bool:
    if judgement is not None:
        return any(judgement.in_trash(item.path) for item in cluster)
    return any(_is_in_trash(item.path, trash, cache) for item in cluster)


def plan_group(
    group: ReportGroup,
    mode: str = "shortest",
    trash: str | None = None,
    cache: CanonicalCache | None = None,
    *,
    keep_path: str | None = None,
    policy: ProtectionPolicy | None = None,
    judgement: PathJudgement | None = None,
    clusters: list[list[ReportFile]] | None = None,
    remove_paths: Iterable[str] | None = None,
) -> tuple[list[ReportFile], list[list[ReportFile]], str | None]:
    """返回 (保留簇, 待删簇列表, 问题)。

    处置以物理簇为单位：保留一簇，其余簇整体移走；``remove_paths`` 给出时
    只移走其中勾选的那些簇（单文件操作），但**至少保留一簇**。

    受保护路径的优先级高于 ``--keep`` 策略 —— 系统目录与程序数据目录里的
    文件绝不能被移走，因此**只要有一簇含受保护路径，就强制保留它**，改删
    用户目录里的副本。这比「命中受保护路径就整组放弃」更符合实际：原件在
    Program Files、副本在下载目录时，应当清理下载目录那份。

    基准目录（``[reference] dirs``）同理但更弱：它不是保护，只表示「这一份
    是应保留的原件」。组内有基准簇时强制保留它、移走别处的副本；基准簇本身
    不会被移走，但**不含基准文件的组**照常按策略处置。

    ``trash`` 给出时，已在隔离区里的簇永不作为保留项：否则「活文件」会被移进
    隔离区、而保留项本身就在隔离区，用户随后执行 ``empty`` 就把唯一的数据删光。

    ``keep_path`` 是用户显式选择的保留项（M4 逐组改选）。它**不是**「从
    removals 里减掉这个文件」：选中的路径必须属于报告里的一个完整物理簇，
    且该簇仍要通过受保护/隔离区/忽略等全部校验，否则返回问题让调用方跳过
    该组（契约 §13 要求执行层重跑判定）。

    ``judgement`` 给出时，保护/隔离区判定改走该缓存 —— 它绑定创建时的
    policy 与 trash，调用方传入的 ``policy``/``trash`` 只用于其他逻辑，二者
    必须同源。``clusters`` 给出时必须是该组已按物理身份聚好的完整簇（与
    ``physical_clusters`` 同义，已跳过 unstable）；执行端不传这两个参数。

    ``remove_paths`` 是单文件操作的勾选结果：只移走这些路径所在的簇，其余
    副本保留。它必须满足（否则抛 :class:`RemovalSelectionError`，属请求级
    拒绝而不是跳过该组）：

    * 每个路径都属于该组的物理簇；
    * 不能包含保留簇里的路径；
    * 必须覆盖所选簇的**全部**成员（硬链接整簇移动，不接受半个簇）；
    * 不能包含受保护或位于隔离区的簇；
    * 至少留下一个簇 —— 不允许把整组副本全移走。
    """
    active = policy if policy is not None else default_policy()
    # ``clusters`` 由调用方给出时直接复用（视图层已经聚过簇），避免同一批
    # 文件按物理身份再聚一次；执行端不传，行为不变。
    if clusters is None:
        clusters = physical_clusters(group)
    if len(clusters) < 2:
        if not clusters:
            return [], [], "组内没有可处置文件"
        return [], [], "组内只有一份物理数据（硬链接），无可节省空间"

    protected = [
        cluster for cluster in clusters if _is_protected_cluster(cluster, cache, active, judgement)
    ]
    if len(protected) >= 2:
        return [], [], "组内有多份位于受保护目录的数据，无法安全处置"
    reference = [
        cluster for cluster in clusters if _is_reference_cluster(cluster, cache, active, judgement)
    ]
    if len(reference) >= 2:
        return [], [], "组内有多份位于基准目录的数据，无法确定保留哪一份"
    # 受保护簇与基准簇都要保留；不是同一簇时两份都不能动，整组无从处置。
    if protected and reference and protected[0] is not reference[0]:
        return [], [], "组内既有受保护路径又有基准目录副本，无法安全处置"

    if keep_path is not None:
        keep, problem = _resolve_explicit_keeper(
            group, clusters, keep_path, protected, reference, trash, cache, active, judgement
        )
        if problem is not None:
            return [], [], problem
    elif protected:
        # 受保护簇强制保留，但它本身可能就在隔离区里（例如默认隔离区放在
        # %LOCALAPPDATA%，又恰好被扫描到）。此时把活副本移进隔离区、keeper
        # 又是隔离区里的那份，用户随后 empty 就把唯一数据删光。
        usable = [
            cluster for cluster in protected if not _trash_cluster(cluster, trash, cache, judgement)
        ]
        if not usable:
            return [], [], "组内受保护的副本都位于隔离区，无可安全处置的文件"
        keep = usable[0]
    elif reference:
        # 基准目录不是保护，但它标记的「原件」必须留下：保留它、移走别处的
        # 副本。与受保护分支同理，隔离区里的基准副本不能当 keeper。
        usable = [
            cluster for cluster in reference if not _trash_cluster(cluster, trash, cache, judgement)
        ]
        if not usable:
            return [], [], "组内基准目录的副本都位于隔离区，无可安全处置的文件"
        keep = usable[0]
    else:
        outside = [
            cluster for cluster in clusters if not _trash_cluster(cluster, trash, cache, judgement)
        ]
        if not outside:
            return [], [], "组内所有副本都已位于隔离区，无可安全处置的文件"
        keep = choose_keep_cluster(outside, mode)
    removals = [cluster for cluster in clusters if cluster is not keep]
    if remove_paths is not None:
        removals = _select_removal_clusters(
            group, clusters, keep, remove_paths, trash, cache, active, judgement
        )
    if not removals:
        return [], [], "该组没有需要移动的文件"

    for cluster in removals:
        for item in cluster:
            try:
                validate_source_path(item.path)
            except TrashError as exc:
                return [], [], str(exc)
            # 受保护簇已作为 keep 排除；这里命中说明 keep 选错或数据异常
            reason = (
                judgement.protected_reason(item.path)
                if judgement is not None
                else protected_reason(item.path, cache, active)
            )
            if reason is not None:
                return [], [], f"拒绝处置受保护路径：{reason}"
            # 基准目录里的文件绝不能被移走；命中同样说明 keeper 选错。
            reference_reason = (
                judgement.reference_reason(item.path)
                if judgement is not None
                else active.reference_reason(item.path, cache)
            )
            if reference_reason is not None:
                return [], [], f"拒绝处置基准目录中的文件：{reference_reason}"
    return keep, removals, None


def _resolve_explicit_keeper(
    group: ReportGroup,
    clusters: list[list[ReportFile]],
    keep_path: str,
    protected: list[list[ReportFile]],
    reference: list[list[ReportFile]],
    trash: str | None,
    cache: CanonicalCache | None,
    policy: ProtectionPolicy,
    judgement: PathJudgement | None = None,
) -> tuple[list[ReportFile], str | None]:
    """把用户选的路径解析成一个完整物理簇，并重跑全部安全判定。

    失败返回 ``([], 原因)``；原因文本直接进预览的 ``skipped``，用户能看懂
    为什么这一组没被接受（改选隔离区副本 / 报告里不存在的路径）。

    **受保护簇可以被选作 keeper**：keeper 是「保留」的那一份，选它恰恰是
    正确的处置（程序数据留下、普通副本移走）。真正的危险是反过来 —— 有受保护
    簇时却选普通簇当 keeper，那会把程序数据移走，下面单独拒绝。基准目录同理：
    选中基准簇是正确处置，选普通簇而把基准副本移走则必须拒绝。
    """
    target_key = os.path.normcase(os.path.abspath(keep_path))
    matched = [
        cluster
        for cluster in clusters
        if any(os.path.normcase(os.path.abspath(item.path)) == target_key for item in cluster)
    ]
    if len(matched) != 1:
        return [], f"保留项不在该组的物理簇中：{keep_path}"
    keep = matched[0]
    # 1) 隔离区副本不能作 keeper：否则活文件被移进隔离区、keeper 又在隔离区，
    #    用户随后 empty 就把唯一的数据删光。
    if _trash_cluster(keep, trash, cache, judgement):
        return [], "不能保留隔离区里的副本作为保留项"
    # 2) 有受保护簇时它必须被保留；用户选普通簇作 keeper 等于要把程序数据移走。
    if protected and keep is not protected[0]:
        return [], "组内有受保护路径，必须保留它"
    # 3) 有基准簇时它同样必须被保留；选普通簇等于把「原件」移走。
    if reference and keep is not reference[0]:
        return [], "组内有基准目录副本，必须保留它"
    return keep, None


def _select_removal_clusters(
    group: ReportGroup,
    clusters: list[list[ReportFile]],
    keep: list[ReportFile],
    remove_paths: Iterable[str],
    trash: str | None,
    cache: CanonicalCache | None,
    policy: ProtectionPolicy,
    judgement: PathJudgement | None,
) -> list[list[ReportFile]]:
    """把用户勾选的待移动路径解析成完整物理簇（单文件操作）。

    只移走勾选的簇，其余副本留在原地。任何不满足「组内 / 非保留 / 整簇 /
    非受保护 / 非隔离区 / 至少留一簇」的选择都抛
    :class:`RemovalSelectionError` —— 这是请求级拒绝，不能静默跳过该组，
    否则用户会以为「勾了 3 个文件，实际一个没动」。
    """
    paths = list(remove_paths)
    keys = [os.path.normcase(os.path.abspath(path)) for path in paths]
    if not keys:
        raise RemovalSelectionError(f"第 {group.id} 组没有勾选任何待移动文件")
    wanted = set(keys)
    if len(wanted) != len(keys):
        raise RemovalSelectionError(f"第 {group.id} 组的待移动文件有重复路径")
    display = {key: path for key, path in zip(keys, paths, strict=True)}

    by_key = {
        os.path.normcase(os.path.abspath(item.path)): cluster
        for cluster in clusters
        for item in cluster
    }
    keep_keys = {os.path.normcase(os.path.abspath(item.path)) for item in keep}
    for key in wanted:
        if key not in by_key:
            raise RemovalSelectionError(
                f"第 {group.id} 组的待移动路径不在该组中：{display[key]}"
            )
        if key in keep_keys:
            raise RemovalSelectionError(f"不能移走保留项（第 {group.id} 组）：{display[key]}")

    selected: list[list[ReportFile]] = []
    for cluster in clusters:
        cluster_keys = {os.path.normcase(os.path.abspath(item.path)) for item in cluster}
        if not (cluster_keys & wanted):
            continue
        if not cluster_keys <= wanted:
            missing = sorted(cluster_keys - wanted)
            raise RemovalSelectionError(
                f"第 {group.id} 组的硬链接簇必须整簇移动，缺少：{display.get(missing[0], missing[0])}"
            )
        if cluster is keep:
            raise RemovalSelectionError(f"不能移走保留项（第 {group.id} 组）")
        if _is_protected_cluster(cluster, cache, policy, judgement):
            raise RemovalSelectionError(f"第 {group.id} 组勾选了受保护文件，拒绝移动")
        if _trash_cluster(cluster, trash, cache, judgement):
            raise RemovalSelectionError(f"第 {group.id} 组勾选了隔离区里的副本，拒绝移动")
        selected.append(cluster)

    if len(clusters) - len(selected) < 1:
        raise RemovalSelectionError(f"第 {group.id} 组至少要保留一份副本，不能全部移走")
    return selected


def _validate_report_paths(document: ReportDocument) -> None:
    """执行任何动作前先整体校验路径合法性（越界/非法即拒绝整个报告）。

    受保护的系统路径不在这里整体拒绝 —— 保留项位于系统目录是正常的（用户
    目录里的副本去重、原件留在 Program Files 很常见）。保护检查在
    :func:`plan_group` 里针对**待删文件**执行，命中即跳过该组。
    """
    for group in document.groups:
        for item in group.files:
            try:
                validate_source_path(item.path)
            except TrashError as exc:
                raise ExecutionError(f"报告包含非法路径，拒绝处理: {exc}") from exc


def build_plan(
    document: ReportDocument,
    options: ApplyOptions,
    group_ids: Iterable[int] | None = None,
    *,
    keep_paths: dict[int, str] | None = None,
    remove_paths: dict[int, tuple[str, ...]] | None = None,
) -> DisposalPlan:
    """把报告算成一份可预览、可执行的处置计划。

    ``group_ids`` 给出时只处理这些组（Web 的勾选），否则处理全部符合条件的组。
    ``keep_paths`` 是逐组显式保留项（M4）；未给出的组按策略选保留项。
    ``remove_paths`` 是逐组待移动文件（单文件操作）；未给出的组按策略移走
    保留项之外的全部簇。选择不合法时抛 :class:`RemovalSelectionError`。
    这里不写任何文件，因此可以安全地用于「执行前预览」。
    """
    if document.partial:
        raise ExecutionError("报告标记为 partial（扫描未完成），拒绝处理")
    _validate_report_paths(document)

    selected = set(group_ids) if group_ids is not None else None
    mode = options.keep_mode if options.keep_mode != "ask" else "shortest"
    chosen = dict(keep_paths or {})
    removals = dict(remove_paths or {})
    plan = DisposalPlan(mode=mode)
    cache = CanonicalCache()
    policy = options.protection if options.protection is not None else default_policy()
    # 一次计划一个判定缓存：全选处置时同一文件只判定一次，本会话实测
    # 可把「保护/隔离区」判定的 realpath 次数从按文件降到按目录。
    judgement = PathJudgement(policy, options.trash_dir, cache)

    for group in document.groups:
        if selected is not None and group.id not in selected:
            continue
        if group.id in options.skip_group_ids:
            plan.skipped.append((group.id, "已处置或已忽略"))
            continue
        if group.status != "confirmed":
            plan.skipped.append((group.id, "非确认组"))
            continue
        # 忽略目录里的文件既不展示也不处置；跨忽略边界的分组按剩余副本重算，
        # 剩余不足两份就直接跳过，绝不「看不见却动了它」。
        effective = effective_group(group, options.ignore)
        if effective is None:
            plan.skipped.append((group.id, "组内文件位于忽略目录"))
            continue
        if effective.savings_bytes < options.min_savings:
            plan.skipped.append((group.id, "低于最小可节省阈值"))
            continue
        keep, removals_found, problem = plan_group(
            effective,
            mode,
            trash=options.trash_dir,
            cache=cache,
            keep_path=chosen.get(group.id),
            policy=policy,
            judgement=judgement,
            remove_paths=removals.get(group.id),
        )
        if problem is not None:
            plan.skipped.append((group.id, problem))
            continue
        freed = sum(_cluster_occupancy(cluster, group.size) for cluster in removals_found)
        # 只移走组内一部分副本时该组仍留有重复，执行后必须停在 partial：
        # 否则 skip_ids 会把整组当「已处置」跳过，剩下的副本再也清不掉。
        complete = len(removals_found) == _remaining_cluster_count(effective, keep)
        plan.groups.append(
            PlannedGroup(
                group_id=group.id,
                keep=keep,
                removals=removals_found,
                freed_bytes=freed,
                complete=complete,
            )
        )
    return plan


def _remaining_cluster_count(group: ReportGroup, keep: list[ReportFile]) -> int:
    """保留簇之外的可处置簇数（``plan_group`` 在未勾选时的默认移除数）。"""
    keep_keys = {os.path.normcase(os.path.abspath(item.path)) for item in keep}
    count = 0
    for cluster in cluster_files(group.files):
        if {os.path.normcase(os.path.abspath(item.path)) for item in cluster} & keep_keys:
            continue
        count += 1
    return count


def execute_plan(
    document: ReportDocument,
    plan: DisposalPlan,
    options: ApplyOptions,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    stats: ApplyStats | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> ApplyStats:
    """执行 :func:`build_plan` 的结果，返回统计。

    ``on_progress(已处理组数, 总组数)`` 每处理完一组回调一次，供 Web 进度条使用。

    ``should_stop`` 只在**组边界**检查：一组文件要么整簇移动、要么不动，
    中途停止会留下「保留项已走、副本还在」的半成品，比多等一组更糟。

    ``stats`` 允许调用方预先提供统计对象：中途抛异常时，异常会穿过这个
    函数，而**已经移动的文件数**只存在于这个对象里。调用方把它留着，就能
    在失败时告诉用户「已经移动了 N 个、可以还原」，而不是报「移动 0 个」。
    """
    by_id = {group.id: group for group in document.groups}
    stats = stats if stats is not None else ApplyStats()
    stats.refused_groups = len(plan.skipped)
    executor = _Executor(document, options, stats)
    total = len(plan.groups)
    try:
        for processed, planned in enumerate(plan.groups, start=1):
            if should_stop is not None and should_stop():
                stats.cancelled = True
                break
            group = by_id.get(planned.group_id)
            if group is None:
                continue
            executor.move_clusters(
                group, planned.keep, planned.removals, plan.mode, complete=planned.complete
            )
            if on_progress is not None:
                on_progress(processed, total)
    finally:
        executor.close()
    return stats


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------


class _Executor:
    """负责一次 apply 会话内的移动、manifest 与计数。"""

    def __init__(self, document: ReportDocument, options: ApplyOptions, stats: ApplyStats) -> None:
        self._document = document
        self._options = options
        self._stats = stats
        self._trash = TrashManager(options.trash_dir)
        self._manifest: Manifest | None = None
        self._cache = CanonicalCache()

    @property
    def stats(self) -> ApplyStats:
        return self._stats

    @property
    def manifest_path(self) -> str | None:
        return self._manifest.path if self._manifest is not None else None

    def _ensure_manifest(self) -> Manifest:
        if self._manifest is None:
            self._trash.ensure()
            # report 字段会被 restore 从任意工作目录读取，必须是绝对路径
            self._manifest = Manifest(self._trash.path, ntpath.abspath(str(self._document.path)))
            self._manifest.save()
            self._stats.manifest_path = self._manifest.path
        return self._manifest

    def close(self) -> None:
        if self._manifest is not None:
            self._manifest.close()

    def move_clusters(
        self,
        group: ReportGroup,
        keep: list[ReportFile],
        removals: list[list[ReportFile]],
        mode: str = "shortest",
        *,
        complete: bool = True,
    ) -> None:
        # 保留簇内的「代表路径」按实际策略选，否则 --keep newest 时会打印错文件
        keeper = choose_keep(keep, mode)
        say(f"  保留: {keeper.path}" + (f"（另有 {len(keep) - 1} 个硬链接路径）" if len(keep) > 1 else ""))
        stats = self._stats
        before = (
            stats.moved_files,
            stats.moved_bytes,
            stats.skipped_files,
            stats.failed_files,
            stats.missing_files,
        )
        if self._options.dry_run:
            self._dry_run_clusters(group, keeper, removals)
        else:
            self._move_clusters_reserved(group, keeper, removals)
        moved = stats.moved_files - before[0]
        skipped = stats.skipped_files - before[2]
        failed = stats.failed_files - before[3]
        missing = stats.missing_files - before[4]
        # 「文件已不在原处」不算阻塞：它多半是上一次部分处置时已经移走的
        # 副本。重试一个 partial 组时，若剩下的文件全部成功、其余都已不存在，
        # 这一组实际上已经处置完，必须允许升级为 handled，否则永远停在
        # 「部分处置」；反之，内容不符、受保护、移动失败才是真正没做完。
        blocked = skipped - missing + failed
        if moved > 0 or (missing > 0 and blocked == 0):
            state = "handled" if blocked == 0 else "partial"
            if not complete and state == "handled" and self._has_leftover_copies(group, keep):
                # 单文件操作只移走了组内一部分副本：这一组还有重复留在原地，
                # 必须停在 partial，否则 skip_ids 会整组跳过，剩下的副本再也
                # 清理不了（用户只能重新扫描）。``complete`` 是按预览时的报告
                # 算的，可能仍列着上一次部分处置已经移走的副本，所以这里要按
                # 磁盘现状复核一次：只剩陈旧条目时应当升级为 handled。
                state = "partial"
            stats.group_results[group.id] = (state, moved, stats.moved_bytes - before[1])
        stats.processed_group_ids.append(group.id)
        stats.handled_groups += 1

    def _count_skip(self, problem: str) -> None:
        self._stats.skipped_files += 1
        if problem == MISSING_PROBLEM:
            self._stats.missing_files += 1

    def _has_leftover_copies(self, group: ReportGroup, keep: list[ReportFile]) -> bool:
        """组内是否还有「保留簇之外、仍可处置且真实存在」的副本。

        报告是预览时的快照，上一次部分处置移走的副本仍可能留在里面。判定
        「这一组是否真的清理干净」必须看磁盘：保留簇之外只要还有一份可处置
        文件真实存在，就说明组内仍留有重复（本次没勾、或移走失败）。

        口径与 ``build_plan`` 的 ``effective_group`` 一致：忽略目录里的簇和
        已在隔离区里的副本都不参与处置，不能因为它们留在原处就永远停在
        ``partial``。
        """
        keep_keys = {os.path.normcase(os.path.abspath(item.path)) for item in keep}
        ignore = self._options.ignore
        trash = self._options.trash_dir
        for cluster in physical_clusters(group):
            if ignore is not None and any(ignore.contains(item.path) for item in cluster):
                continue
            if _trash_cluster(cluster, trash, self._cache):
                continue
            for item in cluster:
                if os.path.normcase(os.path.abspath(item.path)) in keep_keys:
                    continue
                if os.path.isfile(long_path(item.path)):
                    return True
        return False

    def _dry_run_clusters(
        self, group: ReportGroup, keeper: ReportFile, removals: list[list[ReportFile]]
    ) -> None:
        stats = self._stats
        for cluster in removals:
            completed = True
            for item in cluster:
                problem = self._precheck(group, item, keeper)
                if problem is not None:
                    self._count_skip(problem)
                    say(f"  [跳过] {item.path} —— {problem}")
                    completed = False
                    continue
                try:
                    target = self._trash.target_for(item.path)
                except TrashError as exc:
                    stats.skipped_files += 1
                    say(f"  [跳过] {item.path} —— {exc}")
                    completed = False
                    continue
                say(f"  [DRY-RUN] 移动 {item.path} -> {target}")
                stats.moved_files += 1
            if completed:
                stats.moved_bytes += _cluster_occupancy(cluster, group.size)

    def _move_clusters_reserved(
        self, group: ReportGroup, keeper: ReportFile, removals: list[list[ReportFile]]
    ) -> None:
        """先把整组动作登记进 journal 并落盘，再逐个移动。

        每个文件移动前都 fsync 一次 journal 要 27ms/文件，全量处置会多出十几
        分钟；不落盘就移动则违背「崩溃可恢复」：文件已在隔离区、记录却丢了，
        就再也找不回来。折中：整组动作先登记、一次 fsync，然后移动。崩溃最多
        留下「登记了但没移动」的 pending —— restore 把 pending 当可还原时会
        发现目标不存在并跳过，不会误删任何东西。
        """
        stats = self._stats
        # 先预检、后建 manifest：若所有文件都已不在原处（重复执行同一组），
        # 不应留下一个空隔离区目录和 actions:[] 的空 manifest。
        prepared: list[tuple[list[ReportFile], list[tuple[ReportFile, TargetPlan]]]] = []
        for cluster in removals:
            entries: list[tuple[ReportFile, TargetPlan]] = []
            for item in cluster:
                problem = self._precheck(group, item, keeper)
                if problem is not None:
                    self._count_skip(problem)
                    say(f"  [跳过] {item.path} —— {problem}")
                    continue
                try:
                    plan = self._trash.plan_target(item.path)
                except TrashError as exc:
                    stats.skipped_files += 1
                    say(f"  [跳过] {item.path} —— {exc}")
                    continue
                entries.append((item, plan))
            prepared.append((cluster, entries))
        if not any(entries for _, entries in prepared):
            return
        manifest = self._ensure_manifest()
        registered: list[tuple[list[ReportFile], list[tuple[ReportFile, TargetPlan, dict[str, object]]]]] = []
        for cluster, entries in prepared:
            actions: list[tuple[ReportFile, TargetPlan, dict[str, object]]] = []
            for item, plan in entries:
                action = manifest.add(
                    group_id=group.id,
                    source=item.path,
                    target=plan.path,
                    size=group.size,
                    durable=False,
                    # 记录无后缀镜像目标与冲突序号：还原按记录精确重建 dst，
                    # 不再接受「形状对但序号不同」的路径（README 已知限制根治）。
                    dst_base=plan.base,
                    conflict_index=plan.conflict_index,
                )
                actions.append((item, plan, action))
            registered.append((cluster, actions))
        # 整组登记一次性落盘；之后才允许移动
        manifest.sync()
        for cluster, actions in registered:
            all_moved = len(actions) == len(cluster)
            for item, plan, action in actions:
                all_moved = self._move_reserved_one(manifest, item, plan.path, action) and all_moved
            if all_moved:
                # 整簇全部移走才算释放了这份物理数据；有一个失败就保守地不计入
                stats.moved_bytes += _cluster_occupancy(cluster, group.size)

    def _precheck(self, group: ReportGroup, item: ReportFile, keeper: ReportFile) -> str | None:
        # 最后一道防线：无论上层如何规划，受保护路径一律不移动
        protected = protected_reason(item.path, self._cache, self._options.protection)
        if protected is not None:
            return f"受保护路径（{protected}）"
        # 基准目录里的文件同样绝不移动：keeper 若选错，这里兜底拒绝。
        policy = self._options.protection
        active = policy if policy is not None else default_policy()
        reference = active.reference_reason(item.path, self._cache)
        if reference is not None:
            return f"基准目录中的文件（{reference}）"
        problem = _validate_live_file(group, item)
        if problem is not None:
            return problem
        if self._options.verify_content:
            matches, reason = content_matches(item.path, keeper.path, group.size, self._options.sample_size)
            if not matches:
                return f"内容复核失败：{reason}"
        return None

    def _move_reserved_one(
        self,
        manifest: Manifest,
        item: ReportFile,
        target: str,
        action: dict[str, object],
    ) -> bool:
        try:
            os.makedirs(long_path(ntpath.dirname(target)), exist_ok=True)
            shutil.move(item.path, target)
        except OSError:
            if not move_file(item.path, target):
                manifest.mark(action, status="failed", error="移动失败")
                self._stats.failed_files += 1
                say(f"  [失败] {item.path} -> {target}")
                return False
        manifest.mark(action, status="completed")
        self._stats.moved_files += 1
        say(f"  [移动] {item.path} -> {target}")
        return True


def run_apply(
    document: ReportDocument,
    options: ApplyOptions,
    *,
    input_func: Callable[[str], str] = input,
) -> int:
    plan = build_plan(document, options)
    say(f"报告: {document.path}")
    say(f"trash: {options.trash_dir}    模式: {'dry-run（不移动）' if options.dry_run else '实际移动'}")
    say()

    if plan.skipped:
        reason_counts: dict[str, int] = {}
        for _, problem in plan.skipped:
            reason_counts[problem] = reason_counts.get(problem, 0) + 1
        summary = "，".join(
            f"{reason} {count} 组" for reason, count in sorted(reason_counts.items(), key=lambda item: -item[1])
        )
        say(f"跳过 {len(plan.skipped)} 组：{summary}")
        for group_id, problem in plan.skipped[:10]:
            say(f"  [跳过组 #{group_id}] {problem}")
        if len(plan.skipped) > 10:
            say(f"  …… 另有 {len(plan.skipped) - 10} 组")
        say()

    has_confirmed = any(group.status == "confirmed" for group in document.groups)
    if not plan.groups:
        say("没有可处理的确认重复组。")
        return 0 if has_confirmed else 1

    try:
        executor = _Executor(document, options, ApplyStats())
    except TrashError as exc:
        raise ExecutionError(str(exc)) from exc
    stats = executor.stats
    stats.refused_groups = len(plan.skipped)
    applicable = [group for group in document.groups if group.id in {item.group_id for item in plan.groups}]
    try:
        if options.assume_yes:
            for group in applicable:
                _apply_with_strategy(group, options, executor)
        else:
            _interactive(applicable, options, executor, input_func=input_func)
    finally:
        executor.close()

    if not options.dry_run and stats.group_results:
        try:
            saved = record_apply_result(document, stats.group_results, manifest=executor.manifest_path)
        except OSError:
            saved = False
        if saved:
            say(f"已记录 {len(stats.group_results)} 组的处置状态（下次加载报告时显示为已处置）")
        else:
            say("  [警告] 处置状态写入失败；下次加载报告时这些组可能仍显示为待处理（manifest 仍可还原）")
    say()
    prefix = "（dry-run：未移动任何文件）" if options.dry_run else ""
    say(
        f"完成：处理 {stats.handled_groups} 组，移动 {stats.moved_files} 个文件，"
        f"释放 {format_size(stats.moved_bytes)}；跳过 {stats.skipped_files}，失败 {stats.failed_files} {prefix}".rstrip()
    )
    return 0 if has_confirmed else 1


def _apply_with_strategy(group: ReportGroup, options: ApplyOptions, executor: _Executor) -> None:
    mode = options.keep_mode if options.keep_mode != "ask" else "shortest"
    effective = effective_group(group, options.ignore)
    if effective is None:
        say(f"[跳过组 #{group.id}] 组内文件位于忽略目录")
        return
    keep, removals, problem = plan_group(
        effective,
        mode,
        trash=options.trash_dir,
        policy=options.protection,
        # 与 build_plan 同一判定缓存：交互模式重算的 keeper 必须与计划一致
        judgement=PathJudgement(options.protection, options.trash_dir),
    )
    if problem is not None:
        say(f"[跳过组 #{group.id}] {problem}")
        return
    say(f"\n组 #{group.id}（{format_size(group.size)}，可节省 {format_size(effective.savings_bytes)}）")
    executor.move_clusters(group, keep, removals, mode)


def _interactive(
    groups: list[ReportGroup],
    options: ApplyOptions,
    executor: _Executor,
    *,
    input_func: Callable[[str], str],
) -> None:
    decisions: dict[int, str] = {}
    page_start = 0
    page_size = max(1, options.page_size)
    while page_start < len(groups):
        page = groups[page_start : page_start + page_size]
        pending = [group for group in page if group.id not in decisions]
        if not pending:
            page_start += page_size
            continue
        _print_page(page, decisions, page_start, len(groups), options.ignore)
        command = _read_command(input_func, len(page))
        if command == "q":
            say("已退出，已完成操作均已落盘。")
            return
        if command == "p":
            page_start = max(0, page_start - page_size)
            continue
        if command == "s":
            for group in pending:
                decisions[group.id] = "skip"
            page_start += page_size
            continue
        if command == "k":
            for group in pending:
                _apply_with_strategy(group, options, executor)
                decisions[group.id] = "apply"
            page_start += page_size
            continue
        if command == "a":
            for group in groups[page_start:]:
                if group.id in decisions:
                    continue
                _apply_with_strategy(group, options, executor)
                decisions[group.id] = "apply"
            page_start = len(groups)
            continue
        if command.isdigit():
            index = int(command) - 1
            if index >= len(page):
                say("编号超出本页范围。")
                continue
            group = page[index]
            if group.id in decisions:
                say(f"组 #{group.id} 已处理，请选择其他组。")
                continue
            result = _choose_group_files(group, options, executor, input_func=input_func)
            if result:
                decisions[group.id] = result
            continue


def _print_page(
    page: list[ReportGroup],
    decisions: dict[int, str],
    page_start: int,
    total: int,
    ignore: IgnoreList | None = None,
) -> None:
    say()
    say(f"=== 第 {page_start + 1}-{page_start + len(page)} 组 / 共 {total} 组 ===")
    for index, group in enumerate(page, start=1):
        state = decisions.get(group.id)
        marker = {"apply": " [已处理]", "skip": " [已跳过]"}.get(state or "", "")
        effective = effective_group(group, ignore)
        if effective is None:
            say(f"[{index}] #{group.id}  组内文件位于忽略目录，跳过")
            continue
        clusters = physical_clusters(effective)
        links = len(effective.files) - len(clusters)
        link_note = f"，含 {links} 个硬链接路径" if links > 0 else ""
        say(
            f"[{index}] #{group.id}  {format_size(group.size)}  "
            f"可节省 {format_size(effective.savings_bytes)}  "
            f"{len(clusters)} 份物理数据{link_note}{marker}"
        )
        for cluster in clusters:
            for item in cluster:
                flags = []
                if item.unstable:
                    flags.append("不稳定")
                suffix = f"  ({', '.join(flags)})" if flags else ""
                say(f"      - {item.path}{suffix}")
    say()
    say("[k] 本页全部按策略处理  [s] 本页跳过  [1-9] 逐组选择  [a] 全部剩余处理  [p] 上一页  [q] 退出")


def _read_command(input_func: Callable[[str], str], page_length: int) -> str:
    while True:
        try:
            raw = input_func("> ")
        except (EOFError, KeyboardInterrupt):
            return "q"
        command = raw.strip().lower()
        if command in {"k", "s", "a", "p", "q"}:
            return command
        if command.isdigit() and 1 <= int(command) <= page_length:
            return command
        say("无效指令，请按提示输入。")


def _choose_group_files(
    group: ReportGroup,
    options: ApplyOptions,
    executor: _Executor,
    *,
    input_func: Callable[[str], str],
) -> str:
    """返回 "apply" / "skip"；无效输入时返回空串表示本组仍未处理。"""
    effective = effective_group(group, options.ignore)
    if effective is None:
        say(f"[跳过组 #{group.id}] 组内文件位于忽略目录")
        return "skip"
    clusters = physical_clusters(effective)
    if len(clusters) < 2:
        say(f"[跳过组 #{group.id}] 组内只有一份物理数据，无可节省空间")
        return "skip"
    # 与 build_plan / 预览同一判定缓存，交互选择看到的分组与计划一致
    judgement = PathJudgement(options.protection, options.trash_dir)
    protected = [
        cluster
        for cluster in clusters
        if _is_protected_cluster(cluster, policy=options.protection, judgement=judgement)
    ]
    if len(protected) >= 2:
        say(f"[跳过组 #{group.id}] 组内有多份位于受保护目录的数据，无法安全处置")
        return "skip"
    reference = [
        cluster
        for cluster in clusters
        if _is_reference_cluster(cluster, policy=options.protection, judgement=judgement)
    ]
    if len(reference) >= 2:
        say(f"[跳过组 #{group.id}] 组内有多份位于基准目录的数据，无法确定保留哪一份")
        return "skip"
    if protected and reference and protected[0] is not reference[0]:
        say(f"[跳过组 #{group.id}] 组内既有受保护路径又有基准目录副本，无法安全处置")
        return "skip"

    in_trash = [
        cluster for cluster in clusters if _trash_cluster(cluster, options.trash_dir, judgement=judgement)
    ]
    say(f"\n组 #{group.id}（保留其中一份物理数据，其余整簇移走）：")
    for index, cluster in enumerate(clusters, start=1):
        head = cluster[0].path
        extra = f"（另有 {len(cluster) - 1} 个硬链接路径）" if len(cluster) > 1 else ""
        note = ""
        if cluster in protected:
            note = "  [受保护，必须保留]"
        elif cluster in reference:
            note = "  [基准目录，必须保留]"
        elif cluster in in_trash:
            note = "  [已在隔离区，不能作为保留项]"
        say(f"  保留 [{index}] {head}{extra}{note}")
        for item in cluster[1:]:
            say(f"           └ {item.path}")
    while True:
        try:
            raw = input_func("> 输入保留编号，或 [s] 跳过该组: ")
        except (EOFError, KeyboardInterrupt):
            return ""
        command = raw.strip().lower()
        if command == "s":
            return "skip"
        if command.isdigit() and 1 <= int(command) <= len(clusters):
            keep = clusters[int(command) - 1]
            # 用户选择不得覆盖系统保护：选错时自动改选受保护簇
            if protected and keep is not protected[0]:
                say(f"该选择会把受保护路径移走，已改为保留：{protected[0][0].path}")
                keep = protected[0]
            # 基准目录里的「原件」同样不能被移走
            elif reference and keep is not reference[0]:
                say(f"该选择会把基准目录中的文件移走，已改为保留：{reference[0][0].path}")
                keep = reference[0]
            # 同理不能把隔离区里的副本选作保留项，否则活文件会被移进隔离区
            elif keep in in_trash:
                outside = [cluster for cluster in clusters if cluster not in in_trash]
                if not outside:
                    say(f"[跳过组 #{group.id}] 组内所有副本都已在隔离区，无可安全处置的文件")
                    return "skip"
                replacement = choose_keep_cluster(outside, options.keep_mode if options.keep_mode != "ask" else "shortest")
                say(f"该选择保留的是隔离区里的副本，已改为保留：{replacement[0].path}")
                keep = replacement
            removals = [cluster for cluster in clusters if cluster is not keep]
            executor.move_clusters(group, keep, removals)
            return "apply"
        say("请输入有效编号或 s。")
