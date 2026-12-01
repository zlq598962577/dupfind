"""把忽略清单应用到报告：过滤文件、重算可节省空间。

视图与处置必须用**同一套**过滤规则，否则会出现「页面显示能省 1GB，点下去
却说没有可处置文件」这种自相矛盾。规则有三条：

* 位于忽略目录内的文件不参与任何计算；
* 一个物理簇只要有成员位于忽略目录，整簇都不参与处置 —— 否则会把「忽略
  目录里还留着一份」的簇当成可释放空间、移走它其余的链，既违背「整簇保留
  或整簇移走」的约定，也会高估释放量（数据仍由忽略目录里的链持有）；
* 过滤后不足两个物理簇的组没有可节省空间，整组不再展示、也不处置。
"""

from __future__ import annotations

import ntpath
from dataclasses import dataclass, field

from .ignore import IgnoreList
from .report import ReportFile, ReportGroup


def cluster_key(file: ReportFile) -> str:
    """同一物理文件的键；报告里没有 fileId 时退回路径。

    必须用 ``ntpath.normcase`` 而不是 ``lower()``：它还会统一分隔符并把
    ``/`` 转成 ``\\``，否则同一文件的两种写法会被当成两个物理簇。
    """
    return file.file_id or ntpath.normcase(str(file.path))


def cluster_files(files: list[ReportFile]) -> list[list[ReportFile]]:
    """按物理身份聚簇，跳过不稳定文件。"""
    clusters: dict[str, list[ReportFile]] = {}
    for item in files:
        if item.unstable:
            continue
        clusters.setdefault(cluster_key(item), []).append(item)
    return list(clusters.values())


def cluster_occupancy(cluster: list[ReportFile], fallback: int = 0) -> int:
    """一簇硬链接的实际占用：只算一份，取成员中最大者。"""
    sizes = [item.size_on_disk if item.size_on_disk is not None else fallback for item in cluster]
    return max(sizes) if sizes else 0


def savings_of_clusters(clusters: list[list[ReportFile]], fallback: int = 0) -> int:
    """按「保留占用最大的一簇」计算可节省空间（与扫描期口径一致）。"""
    if len(clusters) < 2:
        return 0
    occupied = [cluster_occupancy(cluster, fallback) for cluster in clusters]
    return sum(occupied) - max(occupied)


def savings_of(files: list[ReportFile], fallback: int = 0) -> int:
    return savings_of_clusters(cluster_files(files), fallback)


def visible_files(group: ReportGroup, ignore: IgnoreList | None) -> list[ReportFile]:
    if ignore is None or len(ignore) == 0:
        return list(group.files)
    return [item for item in group.files if not ignore.contains(item.path)]


def hidden_files(group: ReportGroup, ignore: IgnoreList | None) -> list[ReportFile]:
    if ignore is None or len(ignore) == 0:
        return []
    return [item for item in group.files if ignore.contains(item.path)]


def removable_clusters(files: list[ReportFile], ignore: IgnoreList | None) -> list[list[ReportFile]]:
    """可参与处置的物理簇：簇内任一文件被忽略就整簇排除。"""
    clusters = cluster_files(files)
    if ignore is None or len(ignore) == 0:
        return clusters
    return [
        cluster
        for cluster in clusters
        if not any(ignore.contains(item.path) for item in cluster)
    ]


def effective_group(group: ReportGroup, ignore: IgnoreList | None) -> ReportGroup | None:
    """过滤忽略目录后的组；可处置簇不足两个时返回 None（整组不再有意义）。"""
    clusters = removable_clusters(group.files, ignore)
    if len(clusters) < 2:
        return None
    files = [item for cluster in clusters for item in cluster]
    return ReportGroup(
        id=group.id,
        status=group.status,
        size=group.size,
        savings_bytes=savings_of_clusters(clusters, group.size),
        files=files,
    )


@dataclass(slots=True)
class ClusterMeta:
    """一个物理簇在「当前 keeper 选择」下的视图信息。

    ``freed_bytes`` 是**如果保留别的簇**时这一簇能释放的占用：卡片上的
    「保留 A（推荐）· 可释放 24MB」与预览/执行的 ``freed`` 同源，避免
    「卡片说 24MB、预览说 12MB」。

    ``movable`` 与 ``can_keep`` 是两件事：受保护簇**不能移走**但**必须保留**；
    组内存在受保护簇时，普通簇可以移走却不能选作 keeper（那会把程序数据移走，
    resolver 会拒绝整组）。前端据此禁用单选，而不是点下去才报错。
    """

    files: list[ReportFile]
    occupancy: int
    protected: str | None = None
    in_trash: bool = False
    ignored: bool = False
    #: 基准目录（reference）：不是保护，但这一簇是「应保留的原件」，必须保留。
    #: 命中时为目录名，供界面展示「基准目录」。
    reference: str | None = None
    #: 能否被选作保留项。默认由 ``movable`` 推出；组内有受保护/基准簇时，普通簇
    #: 会被置为 False（选了就等于把程序数据或原件移走，resolver 会整组拒绝）。
    keepable: bool = True

    @property
    def key(self) -> str:
        return cluster_key(self.files[0]) if self.files else ""

    @property
    def movable(self) -> bool:
        return (
            self.protected is None
            and self.reference is None
            and not self.in_trash
            and not self.ignored
        )

    @property
    def can_keep(self) -> bool:
        return self.keepable and not self.in_trash and not self.ignored


@dataclass(slots=True)
class GroupMeta:
    """一组在当前策略下的完整判定结果（M4 视图/预览共用）。"""

    group_id: int
    clusters: list[ClusterMeta] = field(default_factory=list)
    recommended_keep: str | None = None
    keep_paths: list[str] = field(default_factory=list)
    freed_by_keeper: dict[str, int] = field(default_factory=dict)
    actionable: bool = False
    block_reason: str | None = None

    @property
    def movable_clusters(self) -> int:
        return sum(1 for cluster in self.clusters if cluster.movable)


def clusters_with_meta(
    group: ReportGroup,
    *,
    policy=None,
    trash: str | None = None,
    ignore: IgnoreList | None = None,
    cache=None,
    judgement=None,
) -> GroupMeta:
    """逐簇标注保护/隔离区/忽略状态，并算出每个 keeper 的可释放量。

    这是视图与预览共用的唯一聚簇实现：卡片上的「推荐保留」「可释放」必须
    与 ``build_plan`` 的执行结果同源，不能各算一遍。

    ``cache`` 是 ``safety.CanonicalCache``：批量调用方（一次视图/一次预览）
    必须传入，否则每个文件都要一次 realpath。``judgement`` 是
    ``judgement.PathJudgement``（目录级判定缓存）：给了就复用它，避免同一
    文件在视图、聚簇与 ``plan_group`` 里被重复判定；不给时行为不变。
    注意它绑定创建时的 policy 与 trash，传入的 ``policy``/``trash`` 必须与
    之同源（同时给出不同值会被静默忽略）。
    """
    from .apply import choose_keep, plan_group
    from .protection import default_policy, protected_reason

    active = policy if policy is not None else default_policy()
    meta = GroupMeta(group_id=group.id)
    clusters = cluster_files(group.files)
    for cluster in clusters:
        if judgement is not None:
            protected = next(
                (
                    reason
                    for reason in (judgement.protected_reason(item.path) for item in cluster)
                    if reason is not None
                ),
                None,
            )
            in_trash = any(judgement.in_trash(item.path) for item in cluster)
            reference = next(
                (
                    reason
                    for reason in (judgement.reference_reason(item.path) for item in cluster)
                    if reason is not None
                ),
                None,
            )
        else:
            reasons = [protected_reason(item.path, cache, active) for item in cluster]
            protected = next((reason for reason in reasons if reason is not None), None)
            in_trash = _cluster_in_trash(cluster, trash)
            ref_reasons = [active.reference_reason(item.path, cache) for item in cluster]
            reference = next((reason for reason in ref_reasons if reason is not None), None)
        ignored = bool(ignore is not None and any(ignore.contains(item.path) for item in cluster))
        meta.clusters.append(
            ClusterMeta(
                files=cluster,
                occupancy=cluster_occupancy(cluster, group.size),
                protected=protected,
                in_trash=in_trash,
                ignored=ignored,
                reference=reference,
            )
        )
    # 忽略目录是**整簇**语义：簇内任一文件被忽略，整簇不参与处置（数据仍由
    # 忽略目录里的链持有）。整组是否因此不可处置，要看**剩余可处置簇**是否
    # 仍有 ≥2 个 —— 与 build_plan 的 effective_group 完全一致，不能「有任一
    # 忽略簇就整组放弃」（那会把还能清理的组误标成不可处置）。
    if len(clusters) < 2:
        meta.block_reason = "组内只有一份物理数据（硬链接），无可节省空间"
        return meta
    usable = [cluster for cluster in meta.clusters if not cluster.ignored]
    if len(usable) < 2:
        meta.block_reason = (
            "组内文件位于忽略目录"
            if len(usable) < len(meta.clusters)
            else "组内只有一份物理数据（硬链接），无可节省空间"
        )
        for candidate in meta.clusters:
            candidate.keepable = False
        return meta

    # 与 build_plan 同一口径：先把忽略簇剔掉，再在剩余副本上算 keeper。
    effective = ReportGroup(
        id=group.id,
        status=group.status,
        size=group.size,
        savings_bytes=group.savings_bytes,
        files=[item for cluster in usable for item in cluster.files],
    )
    keep, removals, problem = plan_group(
        effective,
        "shortest",
        trash=trash,
        policy=active,
        cache=cache,
        judgement=judgement,
        # 复用本函数已经聚好的簇：plan_group 内部再聚一次纯属重复计算，
        # 全盘报告（数万文件）上会多花一秒以上。
        clusters=[cluster.files for cluster in usable],
    )
    if problem is not None:
        meta.block_reason = problem
        return meta
    meta.recommended_keep = choose_keep(keep, "shortest").path
    meta.keep_paths = [item.path for item in keep]
    meta.actionable = True
    # 只算可处置簇：忽略目录里的簇不会被移走，把它算进「可释放」会高估。
    total = sum(cluster.occupancy for cluster in usable)
    # 每个簇作为 keeper 时的可释放量。``can_keep`` 是「能不能被用户选作保留项」：
    # 隔离区副本与忽略目录里的簇不能选（选了就等于把活文件移进隔离区）；
    # 受保护簇与基准簇必须保留，所以只有它自己可作 keeper。数字与可选性分开给，
    # 前端禁用单选时仍能显示「保留它 · 可释放 X」。
    protected_clusters = [cluster for cluster in meta.clusters if cluster.protected is not None]
    reference_clusters = [cluster for cluster in meta.clusters if cluster.reference is not None]
    # 受保护优先于基准：组内两者都有时 plan_group 会整组拒绝，这里让受保护簇
    # 保持「唯一可作 keeper」，与执行端一致。
    forced = protected_clusters if protected_clusters else reference_clusters
    keepable = (
        forced
        if forced
        else [cluster for cluster in meta.clusters if cluster.can_keep]
    )
    # 有受保护簇时，普通簇可移走但不能被选作 keeper（resolver 会整组拒绝）；
    # 前端要据此禁用单选，而不是点下去才报错。
    keepable_keys = {cluster.key for cluster in keepable}
    for candidate in meta.clusters:
        candidate.keepable = candidate.key in keepable_keys
    for candidate in keepable:
        meta.freed_by_keeper[choose_keep(candidate.files, "shortest").path] = (
            total - candidate.occupancy
        )
    if meta.recommended_keep not in meta.freed_by_keeper and meta.freed_by_keeper:
        meta.recommended_keep = next(iter(meta.freed_by_keeper))
    return meta


def _cluster_in_trash(cluster: list[ReportFile], trash: str | None) -> bool:
    if not trash:
        return False
    from .apply import _is_in_trash

    return any(_is_in_trash(item.path, trash) for item in cluster)
