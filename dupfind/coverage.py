"""扫描覆盖账：把同大小文件归入互斥的 coverage 七分区。

契约见 ``docs/contracts-v0.2.md`` §8：七项互斥，且
``sum(七项) == scan.coverage.sameSizeFiles``；``validate_coverage`` 是唯一校验入口。

为什么不从 groups 反推：``build_candidate_groups`` 只返回进入候选组的文件，
``Verifier`` 对「采样唯一」「哈希失败」「unstable 丢弃」的文件都不留记录。
所以由 ``Verifier`` 在运行时逐文件打标签（``Verifier.outcomes``），本模块只做装配，
并用「余数归 unprocessed」兜底 —— 任何分支漏标都只会让 unprocessed 偏高，
绝不会出现 ``sum != sameSizeFiles``（那会让写入端校验直接拒绝整份报告）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from .models import FileEntry

#: 七分区名。必须与 ``contracts.COVERAGE_PARTITIONS`` 完全一致，由测试守护。
NAME_FILTERED_OUT = "nameFilteredOut"
SAMPLE_ONLY = "sampleOnly"
CONTENT_COMPARED = "contentCompared"
CONTENT_COMPARE_FAILED = "contentCompareFailed"
SHARED = "shared"
HASH_SKIPPED = "hashSkipped"
UNPROCESSED = "unprocessed"

#: 与 contracts.COVERAGE_PARTITIONS 顺序一致；此处独立列出以避免顶层循环导入
#: （contracts -> safety -> verify -> coverage）。一致性由 tests/test_coverage.py 守护。
_PARTITION_ORDER: tuple[str, ...] = (
    NAME_FILTERED_OUT,
    SAMPLE_ONLY,
    CONTENT_COMPARED,
    CONTENT_COMPARE_FAILED,
    SHARED,
    HASH_SKIPPED,
    UNPROCESSED,
)
_PARTITION_SET = frozenset(_PARTITION_ORDER)
#: 总数键，与 contracts.COVERAGE_TOTAL_KEY 一致。
_TOTAL_KEY = "sameSizeFiles"


def same_size_files(files: Sequence[FileEntry]) -> list[FileEntry]:
    """返回「所在 size 桶成员数 >= 2」的文件；单文件桶不计入覆盖账。

    覆盖账回答的是「这些同大小文件最后怎么处理了」，独一份大小的文件不可能成组，
    不属于这个问题的范围。按路径计数：同一物理文件的多个硬链接路径各算一个。
    """
    bucket_sizes = Counter(entry.size for entry in files)
    return [entry for entry in files if bucket_sizes[entry.size] >= 2]


def compute_coverage(
    files: Sequence[FileEntry],
    *,
    candidates: Sequence[Sequence[FileEntry]],
    outcomes: Mapping[int, str],
) -> dict[str, int]:
    """装配七分区计数，返回含 ``sameSizeFiles`` 的完整对象。

    ``outcomes`` 是 ``id(FileEntry) -> 分区名``：由 ``Verifier`` 在运行时填写。
    没进候选组的同大小文件归 ``nameFilteredOut``；进了候选组却没标签的
    （扫描/校验被取消，或分支漏标）归 ``unprocessed``，由余数兜底。
    """
    # 延迟导入：contracts -> safety -> verify -> coverage 会形成循环，
    # 函数内导入即可在模块加载完成后再取到。
    from .contracts import ContractError, ErrorCode, validate_coverage

    same_size = same_size_files(files)
    total = len(same_size)

    in_candidates: set[int] = set()
    for group in candidates:
        for entry in group:
            in_candidates.add(id(entry))

    counts = {name: 0 for name in _PARTITION_ORDER}
    for entry in same_size:
        if id(entry) not in in_candidates:
            counts[NAME_FILTERED_OUT] += 1
            continue
        tag = outcomes.get(id(entry))
        if tag is None:
            continue  # 未打标签 → 计入下面的余数 → unprocessed
        if tag not in _PARTITION_SET:
            raise ContractError(ErrorCode.REPORT_INVALID, f"未知 coverage 分区: {tag!r}")
        counts[tag] += 1

    assigned = sum(counts[name] for name in _PARTITION_ORDER)
    remaining = total - assigned
    if remaining < 0:
        # 重复计数是 bug，不能 clamp 掩盖：宁可让报告生成失败，也不能写出
        # 一份「看起来覆盖了两次」的账。
        raise ContractError(
            ErrorCode.REPORT_INVALID,
            f"coverage 重复计数：已分配 {assigned} 超过 sameSizeFiles {total}",
            current={"assigned": assigned, _TOTAL_KEY: total},
        )
    counts[UNPROCESSED] += remaining
    counts[_TOTAL_KEY] = total
    validate_coverage(counts, same_size_files=total)
    return counts
