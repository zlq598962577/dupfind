"""处置计划令牌：预览时冻结计划，执行时只认这一份。

预览与执行之间可能发生很多事：用户改了保留项、报告被重新扫描、隔离区里
多了文件、忽略清单被编辑。旧实现让执行端用请求体重新 ``build_plan``，
于是「预览说保留 A，执行却保留了 B」这类事故只需要一次并发请求。

这里把预览结果固化成 :class:`~dupfind.contracts.PlanToken`（逐组 keeper 与
待移动路径，带摘要），并由服务端 ``PreparedPlan`` 保存完整执行上下文。
执行端只做两件事：验证令牌与上下文没变、按令牌重建 :class:`DisposalPlan`。
重建时只接受报告里真实存在的**完整物理簇**，任何路径对不上就 ``plan_changed``。
"""

from __future__ import annotations

import os
from datetime import datetime

from ..apply import DisposalPlan, PlannedGroup, RemovalSelectionError, choose_keep, plan_group
from ..contracts import (
    MAX_TOKEN_PATHS,
    ContractError,
    ErrorCode,
    PlanGroup,
    PlanItem,
    PlanToken,
    ProtectionVersion,
    ReportFingerprint,
)
from ..ignore import IgnoreList
from ..judgement import PathJudgement
from ..protection import ProtectionPolicy, default_policy
from ..report import ReportDocument, ReportFile, ReportGroup
from ..report_filter import cluster_files, cluster_occupancy, effective_group
from ..safety import CanonicalCache
from ..trash import TrashError, validate_source_path

#: 一次处置的业务硬上限。契约的 ``MAX_TOKEN_GROUPS=1000`` 只是防滥用；
#: 「一次最多 100 组」是产品决策（上百组已无法人工核对），由这里执行。
MAX_BATCH_GROUPS = 100


def _path_key(path: str) -> str:
    """令牌内路径的比较键；与 contracts 的 ``_path_key`` 同义。"""
    return os.path.normcase(os.path.abspath(path))


def current_protection_version(policy: ProtectionPolicy | None = None) -> ProtectionVersion:
    """当前生效的保护策略版本。

    只哈希有效策略（软保护 / 扫描跳过 / 豁免 + 内置版本），不含时间戳：
    否则每次重启摘要都变，所有未执行完的预览都会 409。
    """
    active = policy if policy is not None else default_policy()
    return active.version()


def build_plan_token(
    document: ReportDocument,
    plan: DisposalPlan,
    *,
    report: ReportFingerprint,
    protection: ProtectionVersion,
    previewed_at: datetime | str | None = None,
) -> PlanToken:
    """把 ``build_plan`` 的结果固化成计划令牌。

    只为**可执行组**生成条目：被跳过的组没有 keeper 也没有待移动文件，
    把它们塞进令牌会让 ``items[].keepPath`` 失去意义，也会让执行端误以为
    这些组需要处理。

    ``document`` 保留在签名里是为了与 ``plan_from_token`` 对称、便于调用方
    一眼看出这是同一份报告的计划；本函数不读它，报告一致性由执行端的
    ``plan_from_token`` 重跑 resolver 保证。
    """
    if len(plan.groups) > MAX_BATCH_GROUPS:
        raise ContractError(
            ErrorCode.BATCH_LIMIT_EXCEEDED,
            f"一次最多处置 {MAX_BATCH_GROUPS} 组，请分批预览",
            current={"groups": len(plan.groups), "limit": MAX_BATCH_GROUPS},
        )
    # 路径总数上限必须在这里先查：留给 PlanToken.create 会抛成
    # plan_changed（「请重新预览」），而重新预览会以同样方式失败，
    # 用户陷入死循环。100 组 × 501 路径就能触发，属正常批量。
    total_paths = sum(
        len(planned.keep) + sum(len(cluster) for cluster in planned.removals)
        for planned in plan.groups
    )
    if total_paths > MAX_TOKEN_PATHS:
        raise ContractError(
            ErrorCode.BATCH_LIMIT_EXCEEDED,
            f"一次处置的文件路径超过 {MAX_TOKEN_PATHS} 条，请减少勾选的组",
            current={"paths": total_paths, "limit": MAX_TOKEN_PATHS},
        )
    items: list[PlanItem] = []
    groups: list[PlanGroup] = []
    for planned in plan.groups:
        keep_paths = tuple(item.path for item in planned.keep)
        removals = tuple(item.path for cluster in planned.removals for item in cluster)
        if not keep_paths or not removals:
            # build_plan 不会产出这种组；真出现说明上层逻辑坏了，宁可报错
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {planned.group_id} 组缺少保留项或待移动文件，无法生成计划",
            )
        keeper = choose_keep(planned.keep, plan.mode)
        items.append(PlanItem(group_id=planned.group_id, keep_path=keeper.path))
        groups.append(
            PlanGroup(
                group_id=planned.group_id,
                keep_paths=keep_paths,
                removals=removals,
                skipped=None,
            )
        )
    return PlanToken.create(
        report=report,
        protection=protection,
        policy=plan.mode,
        items=items,
        groups=groups,
        previewed_at=previewed_at if previewed_at is not None else datetime.now().astimezone(),
    )


def _report_group(document: ReportDocument, group_id: int) -> ReportGroup:
    for group in document.groups:
        if group.id == group_id:
            return group
    raise ContractError(
        ErrorCode.PLAN_CHANGED,
        f"报告中已不存在第 {group_id} 组（报告可能已重新扫描），请重新预览",
        current={"groupId": group_id},
    )


def _cluster_keys(cluster: list[ReportFile]) -> frozenset[str]:
    return frozenset(_path_key(item.path) for item in cluster)


def plan_from_token(
    document: ReportDocument,
    token: PlanToken,
    *,
    trash: str,
    ignore: IgnoreList | None = None,
    policy: ProtectionPolicy | None = None,
) -> DisposalPlan:
    """按令牌重建可执行的处置计划；任何不一致都 ``plan_changed``。

    这里**重跑唯一 resolver** ``plan_group``，而不是把令牌里的路径原样
    拼回计划。契约 §13 明确要求：keeper 是否受保护、是否在隔离区、物理簇
    是否完整，必须由执行层判定，不得只看令牌就移动文件。具体地：

    * keeper 若落在隔离区，重建结果会换成活簇 —— 与令牌不符即 ``plan_changed``；
    * removals 若命中受保护路径，resolver 会拒绝该组；
    * 簇数不足、组状态不是 ``confirmed``，都会让 resolver 返回问题。

    再叠加三层一致性校验：

    1. ``keepPaths`` 必须恰好是一个完整物理簇；``removals`` 必须是其余簇里
       **完整**若干簇的并集（单文件操作允许只移走其中一部分，但硬链接簇
       不能拆半，且不能把整组副本全部移走）；
    2. ``items[].keepPath`` 必须属于令牌里的保留簇；
    3. 重建后的路径集合必须与令牌逐路径相同（上面两层已隐含，这里是兜底）。

    ``removals`` 恰好等于保留簇之外的全部簇时，按**整组处置**重建（不把
    它当作显式勾选）：整组预览会把隔离区里的副本也列进待移动集合，显式勾选
    路径却必须以「隔离区副本不能移动」拒绝。只有真正只移走一部分的令牌才
    走显式勾选，校验整簇、非受保护、非隔离区、至少留一份。

    ``ignore`` 必须是预览时**同一份**快照（由 ``PreparedPlan`` 绑定）：
    预览会先按忽略目录过滤再聚簇，用别的快照会算出不同的簇集合。
    """
    plan = DisposalPlan(mode=token.policy)
    cache = CanonicalCache()
    # 与预览端（build_plan）使用同一套判定缓存：执行前重建必须给出与预览
    # 完全相同的 keeper/removals，判定源不一致会让令牌永远对不上。
    judgement = PathJudgement(policy, trash, cache)
    for item, token_group in zip(token.items, token.groups, strict=True):
        report_group = _report_group(document, token_group.group_id)
        if report_group.status != "confirmed":
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组已不是确认组，请重新预览",
                current={"groupId": token_group.group_id},
            )
        # 与 build_plan 同一口径：先按忽略目录过滤，再按物理身份聚簇。
        effective = effective_group(report_group, ignore)
        if effective is None:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组在忽略目录过滤后已无可处置文件，请重新预览",
                current={"groupId": token_group.group_id},
            )
        # 令牌里的 keeper 是用户在预览时确认的保留项：resolver 必须按它重算，
        # 而不是按策略另选一个。用户改选的安全性由 resolver 复核（受保护路径、
        # 隔离区副本、簇完整性都会让它返回问题）。
        clusters = cluster_files(effective.files)
        keep_keys = frozenset(_path_key(path) for path in token_group.keep_paths)
        removal_keys = frozenset(_path_key(path) for path in token_group.removals)
        matched = [cluster for cluster in clusters if _cluster_keys(cluster) == keep_keys]
        if len(matched) != 1:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的保留项已不是报告里的完整物理簇，请重新预览",
                current={"groupId": token_group.group_id},
            )
        keep = matched[0]
        remaining = [cluster for cluster in clusters if cluster is not keep]
        all_keys = frozenset(
            _path_key(entry.path) for cluster in remaining for entry in cluster
        )
        # 整组处置（令牌的 removals 恰好是保留簇之外的全部簇）沿用默认语义：
        # 那里会把「已在隔离区的副本」也算进待移动集合，而显式勾选路径会以
        # 「隔离区副本不能移动」拒绝它。若不分流，旧令牌（以及任何含隔离区
        # 副本的整组预览）会在执行端永远 409。
        selection = None if removal_keys == all_keys else token_group.removals
        try:
            resolved_keep, resolved_removals, problem = plan_group(
                effective,
                token.policy,
                trash=trash,
                cache=cache,
                policy=policy,
                keep_path=item.keep_path,
                judgement=judgement,
                remove_paths=selection,
            )
        except RemovalSelectionError as exc:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的待移动文件不合法：{exc}，请重新预览",
                current={"groupId": token_group.group_id},
            ) from exc
        if problem is not None:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组无法安全处置：{problem}，请重新预览",
                current={"groupId": token_group.group_id},
            )
        if _cluster_keys(keep) != _cluster_keys(resolved_keep):
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的保留项在执行层判定中已变化"
                "（受保护或位于隔离区），请重新预览",
                current={"groupId": token_group.group_id},
            )
        # 待移动集合必须是「若干完整簇」的并集：逐簇求交，任何一簇只有部分
        # 路径被选中就拒绝（硬链接整簇移动，不能拆半）。
        if not removal_keys or not removal_keys <= all_keys:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的待移动文件与报告不一致，请重新预览",
                current={"groupId": token_group.group_id},
            )
        for cluster in remaining:
            keys = _cluster_keys(cluster)
            if keys & removal_keys and not keys <= removal_keys:
                raise ContractError(
                    ErrorCode.PLAN_CHANGED,
                    f"第 {token_group.group_id} 组的硬链接簇必须整簇移动，请重新预览",
                    current={"groupId": token_group.group_id},
                )
        resolved_removal_keys = frozenset(
            _path_key(entry.path) for cluster in resolved_removals for entry in cluster
        )
        if resolved_removal_keys != removal_keys:
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的待移动文件在执行层判定中已变化，请重新预览",
                current={"groupId": token_group.group_id},
            )
        if _path_key(item.keep_path) not in _cluster_keys(keep):
            raise ContractError(
                ErrorCode.PLAN_CHANGED,
                f"第 {token_group.group_id} 组的保留项与计划不一致，请重新预览",
                current={"groupId": token_group.group_id},
            )
        for path in (*token_group.keep_paths, *token_group.removals):
            try:
                validate_source_path(path)
            except TrashError as exc:
                raise ContractError(
                    ErrorCode.PLAN_CHANGED,
                    f"计划包含非法路径，请重新预览：{exc}",
                    current={"path": path},
                ) from exc
        freed = sum(cluster_occupancy(cluster, report_group.size) for cluster in resolved_removals)
        plan.groups.append(
            PlannedGroup(
                group_id=token_group.group_id,
                keep=keep,
                removals=resolved_removals,
                freed_bytes=freed,
                # 只移走一部分副本时该组仍留有重复，执行后停在 partial。
                complete=removal_keys == all_keys,
            )
        )
    return plan


def plan_requires_confirmation(plan: DisposalPlan) -> bool:
    """规模阈值：与 CLI 的 DELETE 二次确认同等对待。

    常量由 ``web.disposal`` 定义，这里只做判断，避免两处各写一套阈值。
    组数阈值用 ``>=``：``MAX_BATCH_GROUPS`` 已经把上限卡在 100，若再要求
    ``> 100`` 才确认，这条分支永远走不到（100 组恰好是最坏情况，正该确认）。
    """
    from .disposal import (
        CONFIRM_THRESHOLD_BYTES,
        CONFIRM_THRESHOLD_FILES,
        CONFIRM_THRESHOLD_GROUPS,
    )

    return (
        plan.file_count > CONFIRM_THRESHOLD_FILES
        or plan.freed_bytes > CONFIRM_THRESHOLD_BYTES
        or plan.group_count >= CONFIRM_THRESHOLD_GROUPS
    )


__all__ = [
    "build_plan_token",
    "current_protection_version",
    "plan_from_token",
    "plan_requires_confirmation",
]
