"""v0.2 契约：序列化往返、纳秒精度、未知字段、错误码与 24 小时边界。"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta, timezone

import pytest

from dupfind.contracts import (
    BUILTIN_PROTECTION_VERSION,
    COVERAGE_PARTITIONS,
    COVERAGE_TOTAL_KEY,
    ERROR_CODES,
    ERROR_HTTP_STATUS,
    FRESHNESS_AGE_UNKNOWN,
    FRESHNESS_EXPIRED,
    FRESHNESS_FRESH,
    KIND_PLAN_TOKEN,
    KIND_REPORT_FINGERPRINT,
    KIND_RESTORE_TOKEN,
    KIND_TRASH_FINGERPRINT,
    MAX_TOKEN_GROUPS,
    MAX_TOKEN_PATHS,
    PLAN_TOKEN_TTL_SECONDS,
    PROTECTION_SCHEMA_VERSION,
    REPORT_MAX_AGE_SECONDS,
    RESTORE_CONFLICT_MODES,
    ContractError,
    ErrorCode,
    ManifestEntry,
    PayloadEntry,
    PlanGroup,
    PlanItem,
    PlanToken,
    ProtectionVersion,
    ReportFingerprint,
    RestoreToken,
    TrashFingerprint,
    canonical_json,
    coverage_total,
    digest_json,
    error_body,
    manifests_digest,
    ns_from_json,
    ns_to_json,
    payload_digest,
    report_age_seconds,
    report_freshness,
    report_path_key,
    sha256_digest,
    validate_coverage,
)
from dupfind.report import load_report

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="dupfind 仅支持 Windows")

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
REPORT_PATH = r"F:\reports\dupfind-report.json"
TRASH_PATH = r"F:\_dupfind_trash"
KEEP_A = r"F:\photos\a.jpg"
KEEP_B = r"F:\photos\b.jpg"
REMOVE_A = r"F:\backup\a.jpg"
REMOVE_B = r"F:\backup\b.jpg"
MANIFEST_1 = r"F:\_dupfind_trash\manifest-20261129-100000.json"
MANIFEST_2 = r"F:\_dupfind_trash\manifest-20261129-110000.json"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
BIG_NS = 9007199254740993  # 2^53 + 1


def _fingerprint(**overrides: object) -> ReportFingerprint:
    values: dict[str, object] = {
        "path": REPORT_PATH,
        "size": 1048576,
        "mtime_ns": 1700000000123456789,
        "scan_started_at": "2026-11-29T10:00:00+08:00",
    }
    values.update(overrides)
    return ReportFingerprint(**values)  # type: ignore[arg-type]


def _protection(**overrides: object) -> ProtectionVersion:
    values: dict[str, object] = {
        "enabled": True,
        "soft": (r"F:\AppData\Local",),
        "scan_skip": (),
        "exempt": (),
    }
    values.update(overrides)
    return ProtectionVersion.create(**values)  # type: ignore[arg-type]


def _payload_entry(relpath: str = r"F\a.txt", **overrides: object) -> PayloadEntry:
    values: dict[str, object] = {
        "relpath": relpath,
        "size": 4096,
        "mtime_ns": 1700000000200000000,
        "nlink": 1,
        "identity": "id-1",
    }
    values.update(overrides)
    return PayloadEntry(**values)  # type: ignore[arg-type]


def _manifest_entry(path: str = MANIFEST_1, **overrides: object) -> ManifestEntry:
    values: dict[str, object] = {
        "path": path,
        "size": 512,
        "mtime_ns": 1700000000300000000,
    }
    values.update(overrides)
    return ManifestEntry(**values)  # type: ignore[arg-type]


def _trash(**overrides: object) -> TrashFingerprint:
    values: dict[str, object] = {
        "path": TRASH_PATH,
        "payload": (_payload_entry(),),
        "manifests": (_manifest_entry(),),
        "marker_sha256": DIGEST_A,
        "allocated_bytes": 4096,
        "skipped_links": 0,
        "keep_manifests": True,
        "truncated": False,
    }
    values.update(overrides)
    return TrashFingerprint.create(**values)  # type: ignore[arg-type]


def _group(
    group_id: int,
    keep: tuple[str, ...] | list[str],
    removals: tuple[str, ...] | list[str],
    skipped: str | None = None,
) -> PlanGroup:
    return PlanGroup(
        group_id=group_id,
        keep_paths=tuple(sorted(keep, key=report_path_key)),
        removals=tuple(sorted(removals, key=report_path_key)),
        skipped=skipped,
    )


def _plan_token(**overrides: object) -> PlanToken:
    values: dict[str, object] = {
        "report": _fingerprint(),
        "protection": _protection(),
        "policy": "shortest",
        "items": (PlanItem(group_id=1, keep_path=KEEP_A),),
        "groups": (_group(1, [KEEP_A], [REMOVE_A]),),
        "previewed_at": "2026-11-29T10:05:00+08:00",
    }
    values.update(overrides)
    return PlanToken.create(**values)  # type: ignore[arg-type]


def _restore_token(**overrides: object) -> RestoreToken:
    values: dict[str, object] = {
        "report": _fingerprint(),
        "trash": _trash(),
        "manifest_signature": DIGEST_B,
        "on_conflict": "skip",
        "effective_group_ids": (1,),
        "preview_digest": DIGEST_C,
        "issued_at": "2026-11-29T10:06:00+08:00",
    }
    values.update(overrides)
    return RestoreToken.create(**values)  # type: ignore[arg-type]


def _json_roundtrip(payload: dict[str, object]) -> dict[str, object]:
    return json.loads(json.dumps(payload, ensure_ascii=False))


def _walk_ns_strings(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"mtimeNs", "latestManifestMtimeNs"}:
                assert item is None or isinstance(item, str), (key, item)
            _walk_ns_strings(item)
    elif isinstance(value, list):
        for item in value:
            _walk_ns_strings(item)


# ---------------------------------------------------------------------------
# 纳秒精度
# ---------------------------------------------------------------------------


def test_mtime_ns_is_serialized_as_decimal_string() -> None:
    fingerprint = _fingerprint(mtime_ns=BIG_NS)
    payload = fingerprint.to_dict()
    assert payload["mtimeNs"] == "9007199254740993"
    assert isinstance(payload["mtimeNs"], str)
    assert ReportFingerprint.from_dict(_json_roundtrip(payload)).mtime_ns == BIG_NS


def test_all_contract_objects_keep_ns_as_strings() -> None:
    plan = _plan_token()
    restore = _restore_token()
    for payload in (plan.to_dict(), restore.to_dict(), _trash().to_dict()):
        _walk_ns_strings(_json_roundtrip(payload))


def test_mtime_ns_accepts_int64_limits() -> None:
    assert ns_to_json(2**63 - 1) == "9223372036854775807"
    assert ns_from_json("9223372036854775807") == 2**63 - 1
    assert ns_to_json(-(2**63)) == "-9223372036854775808"
    assert ns_from_json("-9223372036854775808") == -(2**63)


@pytest.mark.parametrize(
    "value",
    [
        1700000000123456789,
        True,
        1.0,
        None,
    ],
)
def test_mtime_ns_rejects_json_numbers(value: object) -> None:
    payload = _fingerprint().to_dict()
    payload["mtimeNs"] = value
    with pytest.raises(ContractError) as excinfo:
        ReportFingerprint.from_dict(payload)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


@pytest.mark.parametrize(
    "value",
    ["", "1.0", "1e9", "+1", "007", "-0", " 1", "1 ", "0x10", "\uff19", "1" * 21],
)
def test_mtime_ns_rejects_malformed_strings(value: str) -> None:
    with pytest.raises(ValueError):
        ns_from_json(value)


def test_mtime_ns_rejects_out_of_int64_range() -> None:
    with pytest.raises(ValueError):
        ns_from_json("9223372036854775808")
    with pytest.raises(ValueError):
        ns_to_json(2**63)


def test_non_ns_integers_stay_in_js_safe_range() -> None:
    with pytest.raises(ContractError):
        _fingerprint(size=2**53)
    with pytest.raises(ContractError):
        _trash(allocated_bytes=2**53)
    with pytest.raises(ContractError):
        PlanItem(group_id=2**53, keep_path=KEEP_A)
    # 纳秒走十进制字符串，仍允许完整 int64。
    assert ns_to_json(2**63 - 1) == "9223372036854775807"


# ---------------------------------------------------------------------------
# ReportFingerprint
# ---------------------------------------------------------------------------


def test_report_fingerprint_roundtrip() -> None:
    fingerprint = _fingerprint(sha256=DIGEST_A)
    payload = fingerprint.to_dict()
    assert payload["kind"] == KIND_REPORT_FINGERPRINT
    assert ReportFingerprint.from_dict(payload) == fingerprint
    assert ReportFingerprint.from_dict(_json_roundtrip(payload)) == fingerprint


def test_report_fingerprint_sha256_is_optional() -> None:
    fingerprint = _fingerprint()
    payload = fingerprint.to_dict()
    assert "sha256" not in payload
    assert ReportFingerprint.from_dict(payload) == fingerprint
    payload["sha256"] = None
    assert ReportFingerprint.from_dict(payload) == fingerprint
    payload["sha256"] = "not-a-digest"
    with pytest.raises(ContractError):
        ReportFingerprint.from_dict(payload)


def test_report_fingerprint_rejects_unknown_fields() -> None:
    payload = _fingerprint().to_dict()
    payload["futureOptionalField"] = {"nested": [1, 2, 3]}
    with pytest.raises(ContractError) as excinfo:
        ReportFingerprint.from_dict(payload)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


def test_report_v1_document_tolerates_unknown_fields(tmp_path) -> None:
    # 报告文档的向前兼容由 load_report 负责；契约对象本身保持严格。
    payload = {
        "version": 1,
        "scan": {
            "root": r"F:\data",
            "startedAt": "2026-11-29T10:00:00+08:00",
            "partial": False,
            "futureOptionalField": {"nested": True},
        },
        "groups": [],
        "futureTopLevel": [1, 2, 3],
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    document = load_report(path)
    assert document.version == 1
    assert document.raw_scan["futureOptionalField"] == {"nested": True}
    assert document.groups == []


def test_report_fingerprint_rejects_missing_fields() -> None:
    payload = _fingerprint().to_dict()
    del payload["scanStartedAt"]
    with pytest.raises(ContractError) as excinfo:
        ReportFingerprint.from_dict(payload)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


@pytest.mark.parametrize("started_at", ["", "not-a-time", "x" * 65, "x" * 1024, "a\r\nb"])
def test_report_fingerprint_invalid_started_at_still_parses(started_at: str) -> None:
    fingerprint = _fingerprint(scan_started_at=started_at)
    assert ReportFingerprint.from_dict(_json_roundtrip(fingerprint.to_dict())) == fingerprint
    assert report_freshness(started_at, now=NOW) == FRESHNESS_AGE_UNKNOWN


@pytest.mark.parametrize(
    "overrides",
    [
        {"path": "relative\\report.json"},
        {"path": r"\\server\share\report.json"},
        {"path": r"\\?\F:\reports\report.json"},
        {"path": r"F:/reports/report.json"},
        {"path": r"F:\reports\..\report.json"},
        {"path": "F:\\reports\\bad."},
        {"path": "F:\\reports\\bad "},
        {"path": "F:\\CON\\report.json"},
        {"path": "F:\\reports\\con.txt"},
        {"path": "F:\\reports\\" + "x" * 256 + ".json"},
        {"path": "F:\\reports\\a\x85b.txt"},
        {"path": "F:\\"},
        {"scan_started_at": "x" * 1025},
        {"size": -1},
        {"size": True},
        {"size": 1.0},
        {"mtime_ns": True},
        {"scan_started_at": 123},
        {"sha256": "A" * 64},
    ],
)
def test_report_fingerprint_rejects_invalid_input(overrides: dict[str, object]) -> None:
    with pytest.raises(ContractError) as excinfo:
        _fingerprint(**overrides)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


def test_report_fingerprint_rejects_wrong_kind() -> None:
    with pytest.raises(ContractError):
        _fingerprint(kind="trash_fingerprint")


def test_report_path_key_normalizes_case() -> None:
    assert report_path_key(r"F:\REPORTS\dupfind-report.json") == report_path_key(REPORT_PATH)
    # '..' 段在语法层就拒绝，不靠 abspath 折叠；否则两个不同来源会被拼成同一键。
    with pytest.raises(ContractError):
        report_path_key(r"F:\REPORTS\..\reports\dupfind-report.json")


@pytest.mark.parametrize(
    "bad",
    [r"\\server\share\a.json", r"C:relative.json", r"F:/reports/a.json", r"F:\reports\..\..\a.json", r"\\?\F:\a.json"],
)
def test_report_path_key_rejects_non_absolute(bad: str) -> None:
    with pytest.raises(ContractError) as excinfo:
        report_path_key(bad)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


def test_report_fingerprint_same_as_compares_identity_fields() -> None:
    base = _fingerprint(sha256=DIGEST_A)
    same_spelling = _fingerprint(path=r"f:\REPORTS\dupfind-report.json", sha256=DIGEST_A)
    assert base.same_as(same_spelling)
    assert not base.same_as(_fingerprint(mtime_ns=1700000000123456788, sha256=DIGEST_A))
    assert not base.same_as(_fingerprint(sha256=DIGEST_B))
    assert not base.same_as(object())


# ---------------------------------------------------------------------------
# TrashFingerprint 与摘要算法
# ---------------------------------------------------------------------------


def test_trash_fingerprint_roundtrip() -> None:
    trash = _trash()
    payload = trash.to_dict()
    assert payload["kind"] == KIND_TRASH_FINGERPRINT
    assert payload["latestManifestMtimeNs"] == "1700000000300000000"
    assert TrashFingerprint.from_dict(payload) == trash
    assert TrashFingerprint.from_dict(_json_roundtrip(payload)) == trash


def test_trash_fingerprint_rejects_unknown_fields() -> None:
    payload = _trash().to_dict()
    payload["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        TrashFingerprint.from_dict(payload)
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED


def test_trash_fingerprint_latest_mtime_rejects_json_number() -> None:
    payload = _trash().to_dict()
    payload["latestManifestMtimeNs"] = 1700000000300000000
    with pytest.raises(ContractError) as excinfo:
        TrashFingerprint.from_dict(payload)
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED


def test_trash_fingerprint_same_as_normalizes_path_case() -> None:
    upper = _trash(path=r"F:\_DUPFIND_TRASH")
    lower = _trash(path=r"f:\_dupfind_trash")
    assert upper.same_as(lower)
    assert upper.same_identity(lower)


def test_trash_fingerprint_same_identity_ignores_unrelated_payload_changes() -> None:
    base = _trash()
    extra_batch = _trash(
        payload=(
            _payload_entry(),
            _payload_entry(r"F\other.txt", identity="id-2"),
        ),
        allocated_bytes=8192,
    )
    assert base.same_identity(extra_batch)
    assert not base.same_as(extra_batch)
    assert not base.same_identity(_trash(marker_sha256="b" * 64))
    assert not base.same_identity(_trash(truncated=True))


def test_trash_fingerprint_create_counts_rows_and_latest() -> None:
    trash = _trash(
        payload=(
            _payload_entry(r"F\a.txt"),
            _payload_entry(r"F\dir\b.txt", identity="id-2"),
        ),
        manifests=(
            _manifest_entry(MANIFEST_1, mtime_ns=100),
            _manifest_entry(MANIFEST_2, mtime_ns=200),
        ),
        allocated_bytes=8192,
    )
    assert trash.file_count == 2
    assert trash.manifest_count == 2
    assert trash.latest_manifest_mtime_ns == 200
    assert trash.bytes == 8192


def test_trash_fingerprint_empty_trash_still_has_digests() -> None:
    trash = _trash(payload=(), manifests=())
    assert trash.file_count == 0
    assert trash.manifest_count == 0
    assert trash.latest_manifest_mtime_ns is None
    assert trash.payload_sha256 == sha256_digest("[]")


def test_trash_fingerprint_manifest_count_invariant() -> None:
    with pytest.raises(ContractError) as excinfo:
        TrashFingerprint(
            path=TRASH_PATH,
            file_count=0,
            bytes=0,
            manifest_count=1,
            latest_manifest_mtime_ns=None,
            skipped_links=0,
            keep_manifests=True,
            payload_sha256=DIGEST_A,
            manifests_sha256=DIGEST_B,
            marker_sha256=DIGEST_C,
            truncated=False,
        )
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED

    with pytest.raises(ContractError):
        TrashFingerprint(
            path=TRASH_PATH,
            file_count=0,
            bytes=0,
            manifest_count=0,
            latest_manifest_mtime_ns=1,
            skipped_links=0,
            keep_manifests=True,
            payload_sha256=DIGEST_A,
            manifests_sha256=DIGEST_B,
            marker_sha256=DIGEST_C,
            truncated=False,
        )


def test_payload_digest_is_order_independent_and_sensitive() -> None:
    first = _payload_entry(r"F\a.txt")
    second = _payload_entry(r"F\dir\b.txt", identity="id-2")
    assert payload_digest([first, second]) == payload_digest([second, first])
    assert payload_digest([first, second]) != payload_digest(
        [_payload_entry(r"F\a.txt", nlink=2), second]
    )
    assert payload_digest([first, second]) != payload_digest(
        [_payload_entry(r"F\a.txt", identity="id-x"), second]
    )
    assert payload_digest([first, second]) != payload_digest(
        [_payload_entry(r"F\a.txt", size=4097), second]
    )


def test_manifests_digest_rejects_duplicate_path_ignoring_case() -> None:
    with pytest.raises(ContractError) as excinfo:
        manifests_digest([_manifest_entry(MANIFEST_1), _manifest_entry(MANIFEST_1.upper())])
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED


def test_payload_digest_deduplicates_exact_relpath_only() -> None:
    with pytest.raises(ContractError) as excinfo:
        payload_digest([_payload_entry("A.txt"), _payload_entry("A.txt")])
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED
    # ß 与 ss 在 NTFS 上是不同文件，不能被 Unicode casefold 折叠成重复。
    assert payload_digest([_payload_entry("straße.txt"), _payload_entry("strasse.txt")])


def test_manifests_digest_normalizes_path_case() -> None:
    upper = _manifest_entry(r"F:\TRASH\manifest-1.json")
    lower = _manifest_entry(r"f:\trash\manifest-1.json")
    assert manifests_digest([upper]) == manifests_digest([lower])
    assert manifests_digest([upper]) != manifests_digest([_manifest_entry(r"F:\TRASH\manifest-1.json", size=1)])


def test_truncated_is_not_in_digests_but_changes_identity() -> None:
    normal = _trash(truncated=False)
    truncated = _trash(truncated=True)
    assert normal.payload_sha256 == truncated.payload_sha256
    assert normal.manifests_sha256 == truncated.manifests_sha256
    assert not normal.same_as(truncated)
    # 两侧都截断时也不能视为同一状态：未枚举到的文件可能不同。
    assert not truncated.same_as(_trash(truncated=True))
    assert normal.to_dict()["truncated"] is False
    assert truncated.to_dict()["truncated"] is True


def test_trash_fingerprint_rejects_invalid_marker_and_counts() -> None:
    with pytest.raises(ContractError):
        _trash(marker_sha256="")
    with pytest.raises(ContractError):
        _trash(allocated_bytes=-1)
    with pytest.raises(ContractError):
        _trash(skipped_links=-1)
    with pytest.raises(ContractError):
        _trash(keep_manifests=1)
    with pytest.raises(ContractError):
        _trash(truncated=0)


def test_trash_create_rejects_non_entry_rows() -> None:
    with pytest.raises(ContractError) as excinfo:
        TrashFingerprint.create(
            path=TRASH_PATH,
            payload=("not-an-entry",),
            manifests=(),
            marker_sha256=DIGEST_A,
            allocated_bytes=0,
        )
    assert excinfo.value.code is ErrorCode.TRASH_CHANGED
    with pytest.raises(ContractError):
        TrashFingerprint.create(
            path=TRASH_PATH,
            payload=(),
            manifests=("not-an-entry",),
            marker_sha256=DIGEST_A,
            allocated_bytes=0,
        )


# ---------------------------------------------------------------------------
# PlanToken
# ---------------------------------------------------------------------------


def test_plan_token_roundtrip() -> None:
    token = _plan_token()
    payload = token.to_dict()
    assert payload["kind"] == KIND_PLAN_TOKEN
    assert len(payload["digest"]) == 64
    assert PlanToken.from_dict(payload) == token
    assert PlanToken.from_dict(_json_roundtrip(payload)) == token


def test_plan_token_create_sorts_items_groups_and_paths() -> None:
    token = PlanToken.create(
        report=_fingerprint(),
        protection=_protection(),
        policy="shortest",
        items=(
            PlanItem(group_id=2, keep_path=KEEP_B),
            PlanItem(group_id=1, keep_path=KEEP_A),
        ),
        groups=(
            _group(2, [KEEP_B], [REMOVE_B]),
            _group(1, [KEEP_A], [REMOVE_A]),
        ),
        previewed_at="2026-11-29T10:05:00+08:00",
    )
    payload = token.to_dict()
    assert [item["groupId"] for item in payload["items"]] == [1, 2]
    assert [group["groupId"] for group in payload["groups"]] == [1, 2]


def test_plan_token_paths_are_sorted_by_path_key() -> None:
    group = _group(1, [KEEP_B, KEEP_A], [REMOVE_B, REMOVE_A])
    token = _plan_token(
        items=(PlanItem(group_id=1, keep_path=KEEP_A),),
        groups=(group,),
    )
    payload = token.to_dict()
    assert payload["groups"][0]["keepPaths"] == sorted([KEEP_A, KEEP_B], key=report_path_key)
    assert payload["groups"][0]["removals"] == sorted([REMOVE_A, REMOVE_B], key=report_path_key)


def test_plan_group_constructor_sorts_report_order() -> None:
    group = PlanGroup(
        group_id=1,
        keep_paths=(KEEP_B, KEEP_A),
        removals=(REMOVE_B, REMOVE_A),
        skipped=None,
    )
    assert group.keep_paths == tuple(sorted([KEEP_A, KEEP_B], key=report_path_key))
    assert group.removals == tuple(sorted([REMOVE_A, REMOVE_B], key=report_path_key))
    token = _plan_token(items=(PlanItem(group_id=1, keep_path=KEEP_A),), groups=(group,))
    assert PlanToken.from_dict(token.to_dict()) == token


def test_plan_group_from_dict_rejects_unsorted_wire() -> None:
    payload = _group(1, [KEEP_A], [REMOVE_A]).to_dict()
    payload["keepPaths"] = [KEEP_B, KEEP_A]
    with pytest.raises(ContractError) as excinfo:
        PlanGroup.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_requires_matching_item_and_group_ids() -> None:
    item = PlanItem(group_id=1, keep_path=KEEP_A)
    with pytest.raises(ContractError) as excinfo:
        _plan_token(items=(item,), groups=(_group(2, [KEEP_A], [REMOVE_A]),))
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_keeper_must_be_in_keep_paths() -> None:
    with pytest.raises(ContractError) as excinfo:
        _plan_token(
            items=(PlanItem(group_id=1, keep_path=KEEP_B),),
            groups=(_group(1, [KEEP_A], [REMOVE_A]),),
        )
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_supports_skipped_groups() -> None:
    token = _plan_token(
        items=(
            PlanItem(group_id=1, keep_path=KEEP_A),
            PlanItem(group_id=2, keep_path=KEEP_B),
        ),
        groups=(
            _group(1, [KEEP_A], [REMOVE_A]),
            _group(2, [], [], skipped="受保护路径"),
        ),
    )
    payload = token.to_dict()
    assert payload["groups"][1] == {
        "groupId": 2,
        "keepPaths": [],
        "removals": [],
        "skipped": "受保护路径",
    }
    assert PlanToken.from_dict(payload) == token
    with pytest.raises(ContractError):
        _group(2, [KEEP_B], [], skipped="受保护路径")


def test_plan_token_rejects_duplicate_paths_across_groups() -> None:
    with pytest.raises(ContractError) as excinfo:
        _plan_token(
            items=(
                PlanItem(group_id=1, keep_path=KEEP_A),
                PlanItem(group_id=2, keep_path=KEEP_B),
            ),
            groups=(
                _group(1, [KEEP_A], [REMOVE_A]),
                _group(2, [KEEP_B], [REMOVE_A]),
            ),
        )
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_tampered_digest() -> None:
    payload = _plan_token().to_dict()
    payload["policy"] = "newest"
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED
    assert "摘要" in excinfo.value.message


def test_plan_token_rejects_tampered_nested_fingerprint() -> None:
    payload = _plan_token().to_dict()
    payload["report"]["mtimeNs"] = "1700000000000000001"
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_tampered_nested_protection() -> None:
    payload = _plan_token().to_dict()
    payload["protection"]["enabled"] = False
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_unknown_fields() -> None:
    payload = _plan_token().to_dict()
    payload["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_unknown_nested_report_field() -> None:
    payload = _plan_token().to_dict()
    payload["report"]["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_bool_version() -> None:
    payload = _plan_token().to_dict()
    payload["version"] = True
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_rejects_noncanonical_order() -> None:
    token = _plan_token(
        items=(
            PlanItem(group_id=1, keep_path=KEEP_A),
            PlanItem(group_id=2, keep_path=KEEP_B),
        ),
        groups=(
            _group(1, [KEEP_A], [REMOVE_A]),
            _group(2, [KEEP_B], [REMOVE_B]),
        ),
    )
    payload = token.to_dict()
    payload["items"].reverse()
    payload["groups"].reverse()
    with pytest.raises(ContractError) as excinfo:
        PlanToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


def test_plan_token_previewed_at_requires_timezone() -> None:
    naive = datetime(2026, 11, 29, 10, 5, 0)
    with pytest.raises(ContractError):
        _plan_token(previewed_at=naive)
    with pytest.raises(ContractError):
        _plan_token(previewed_at="2026-11-29T10:05:00")


def test_plan_token_accepts_datetime_and_normalizes_to_utc() -> None:
    token = _plan_token(previewed_at=NOW)
    assert token.previewed_at == NOW.astimezone(UTC).isoformat(timespec="seconds")
    assert token.previewed_at.endswith("+00:00")


def test_plan_token_timestamp_datetime_and_string_are_equivalent() -> None:
    moment = datetime(2026, 11, 29, 10, 5, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
    from_datetime = _plan_token(previewed_at=moment)
    from_string = _plan_token(previewed_at=moment.isoformat())
    assert from_datetime.previewed_at == from_string.previewed_at
    assert from_datetime.digest == from_string.digest
    utc_string = moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    assert _plan_token(previewed_at=utc_string).digest == from_datetime.digest


def test_plan_token_from_dict_normalizes_timestamp_to_utc() -> None:
    token = _plan_token(previewed_at=NOW)
    payload = token.to_dict()
    same_instant = datetime.fromisoformat(payload["previewedAt"]).astimezone(
        timezone(timedelta(hours=8))
    )
    payload["previewedAt"] = same_instant.isoformat(timespec="seconds")
    parsed = PlanToken.from_dict(payload)
    assert parsed.previewed_at == token.previewed_at
    assert parsed == token


def test_plan_token_direct_construction_roundtrips() -> None:
    """绕过 create 直接构造的令牌也必须能往返，否则等于给 gate 埋 plan_changed。"""
    from dupfind import contracts as contracts_module

    report = _fingerprint()
    protection = _protection()
    items = (PlanItem(1, KEEP_A),)
    groups = (_group(1, [KEEP_A], [REMOVE_A]),)
    previewed_at = "2026-11-29T02:05:00+00:00"
    digest = contracts_module.digest_json(
        contracts_module._plan_token_payload(
            1,
            KIND_PLAN_TOKEN,
            report,
            protection,
            "shortest",
            items,
            groups,
            previewed_at,
        )
    )
    token = PlanToken(
        report=report,
        protection=protection,
        policy="shortest",
        items=items,
        groups=groups,
        previewed_at="2026-11-29T10:05:00+08:00",
        digest=digest,
    )
    assert token.previewed_at == previewed_at
    assert PlanToken.from_dict(token.to_dict()) == token


def test_restore_token_direct_construction_roundtrips() -> None:
    from dupfind import contracts as contracts_module

    report = _fingerprint()
    trash = _trash()
    issued_at = "2026-11-29T02:06:00+00:00"
    digest = contracts_module.digest_json(
        contracts_module._restore_token_payload(
            1,
            KIND_RESTORE_TOKEN,
            report,
            trash,
            DIGEST_B,
            "skip",
            (1,),
            DIGEST_C,
            issued_at,
        )
    )
    token = RestoreToken(
        report=report,
        trash=trash,
        manifest_signature=DIGEST_B,
        on_conflict="skip",
        effective_group_ids=(1,),
        preview_digest=DIGEST_C,
        issued_at="2026-11-29T10:06:00+08:00",
        digest=digest,
    )
    assert token.issued_at == issued_at
    assert RestoreToken.from_dict(token.to_dict()) == token


def test_plan_token_does_not_resolve_filesystem(monkeypatch) -> None:
    import dupfind.contracts as contracts_module

    def _boom(path: str) -> str:
        raise AssertionError("令牌排序/去重不应解析 live 文件系统")

    monkeypatch.setattr(contracts_module, "canonical", _boom)
    token = _plan_token()
    assert PlanToken.from_dict(token.to_dict()) == token


# ---------------------------------------------------------------------------
# RestoreToken
# ---------------------------------------------------------------------------


def test_restore_token_roundtrip() -> None:
    token = _restore_token(effective_group_ids=(2, 1))
    payload = token.to_dict()
    assert payload["kind"] == KIND_RESTORE_TOKEN
    assert payload["effectiveGroupIds"] == [1, 2]
    assert RestoreToken.from_dict(payload) == token
    assert RestoreToken.from_dict(_json_roundtrip(payload)) == token


def test_restore_token_rejects_truncated_trash() -> None:
    with pytest.raises(ContractError) as excinfo:
        _restore_token(trash=_trash(truncated=True))
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


@pytest.mark.parametrize("mode", ["skip", "rename"])
def test_restore_token_accepts_conflict_modes(mode: str) -> None:
    assert _restore_token(on_conflict=mode).on_conflict == mode


@pytest.mark.parametrize("mode", ["overwrite", "SKIP", ""])
def test_restore_token_rejects_unsupported_conflict_modes(mode: str) -> None:
    with pytest.raises(ContractError):
        _restore_token(on_conflict=mode)


def test_restore_token_requires_nonempty_sorted_group_ids() -> None:
    with pytest.raises(ContractError):
        _restore_token(effective_group_ids=())
    with pytest.raises(ContractError):
        _restore_token(effective_group_ids=(1, 1))
    payload = _restore_token(effective_group_ids=(1, 2)).to_dict()
    payload["effectiveGroupIds"].reverse()
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


@pytest.mark.parametrize("bad", [None, {1: 2}, "x", 1])
def test_create_and_digest_entrypoints_require_sequences(bad: object) -> None:
    with pytest.raises(ContractError):
        _plan_token(items=bad)
    with pytest.raises(ContractError):
        _trash(payload=bad)
    with pytest.raises(ContractError):
        _restore_token(effective_group_ids=bad)
    with pytest.raises(ContractError):
        _protection(soft=bad)
    with pytest.raises(ContractError):
        payload_digest(bad)
    with pytest.raises(ContractError):
        manifests_digest(bad)


@pytest.mark.parametrize("bad", [5, True, None, 1.5])
def test_sha256_digest_rejects_non_bytes(bad: object) -> None:
    with pytest.raises(TypeError):
        sha256_digest(bad)


def test_restore_token_rejects_non_string_conflict_and_bool_version() -> None:
    payload = _restore_token().to_dict()
    payload["onConflict"] = 1
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED

    payload = _restore_token().to_dict()
    payload["version"] = True
    with pytest.raises(ContractError):
        RestoreToken.from_dict(payload)


def test_restore_token_rejects_tampered_digest_and_unknown_fields() -> None:
    payload = _restore_token().to_dict()
    payload["onConflict"] = "rename"
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED

    payload = _restore_token().to_dict()
    payload["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


def test_restore_token_rejects_tampered_nested_trash() -> None:
    payload = _restore_token().to_dict()
    payload["trash"]["bytes"] = 8192
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED

    payload = _restore_token().to_dict()
    payload["trash"]["truncated"] = True
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


def test_restore_token_rejects_unknown_nested_trash_field() -> None:
    payload = _restore_token().to_dict()
    payload["trash"]["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        RestoreToken.from_dict(payload)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


# ---------------------------------------------------------------------------
# ProtectionVersion
# ---------------------------------------------------------------------------


def test_protection_version_roundtrip() -> None:
    version = _protection()
    payload = version.to_dict()
    assert payload["schemaVersion"] == PROTECTION_SCHEMA_VERSION
    assert payload["builtinVersion"] == BUILTIN_PROTECTION_VERSION
    assert ProtectionVersion.from_dict(payload) == version


def test_protection_policy_digest_is_order_case_and_duplicate_insensitive() -> None:
    first = ProtectionVersion.create(
        enabled=True,
        soft=[r"F:\AppData\Local", r"F:\Windows"],
        scan_skip=[r"F:\Temp"],
    )
    second = ProtectionVersion.create(
        enabled=True,
        soft=[r"f:\windows", r"F:\AppData\Local", r"F:\AppData\Local"],
        scan_skip=[r"f:\TEMP"],
    )
    assert first.policy_sha256 == second.policy_sha256


def test_protection_policy_digest_tracks_content_but_not_enabled() -> None:
    base = ProtectionVersion.create(enabled=True, soft=[r"F:\AppData\Local"])
    disabled = ProtectionVersion.create(enabled=False, soft=[r"F:\AppData\Local"])
    assert base.policy_sha256 == disabled.policy_sha256
    assert not base.same_as(disabled)
    assert base.policy_sha256 != ProtectionVersion.create(
        enabled=True, soft=[r"F:\AppData\Local", r"F:\Windows"]
    ).policy_sha256
    assert base.policy_sha256 != ProtectionVersion.create(
        enabled=True, soft=[r"F:\AppData\Local"], builtin_version=2
    ).policy_sha256


def test_protection_version_rejects_unknown_fields_and_invalid_values() -> None:
    payload = _protection().to_dict()
    payload["futureOptionalField"] = True
    with pytest.raises(ContractError) as excinfo:
        ProtectionVersion.from_dict(payload)
    assert excinfo.value.code is ErrorCode.CONFIG_INVALID

    for overrides in (
        {"schema_version": 2},
        {"enabled": 1},
        {"policy_sha256": "x"},
        {"builtin_version": 0},
    ):
        payload = _protection().to_dict()
        payload.update(overrides)
        with pytest.raises(ContractError):
            ProtectionVersion.from_dict(payload)


def test_protection_policy_requires_absolute_paths() -> None:
    with pytest.raises(ContractError) as excinfo:
        ProtectionVersion.create(enabled=True, soft=["relative\\dir"])
    assert excinfo.value.code is ErrorCode.CONFIG_INVALID


def test_protection_policy_hash_does_not_resolve_filesystem(monkeypatch) -> None:
    import dupfind.contracts as contracts_module

    def _boom(path: str) -> str:
        raise AssertionError("策略摘要不应解析 live 文件系统")

    monkeypatch.setattr(contracts_module, "canonical", _boom)
    version = ProtectionVersion.create(enabled=True, soft=[r"F:\AppData\Local"])
    assert len(version.policy_sha256) == 64


# ---------------------------------------------------------------------------
# 错误码与错误体
# ---------------------------------------------------------------------------


def test_error_codes_are_frozen() -> None:
    expected = {
        "report_changed": 409,
        "report_changing": 409,
        "report_partial": 409,
        "report_expired": 409,
        "plan_changed": 409,
        "restore_changed": 409,
        "trash_changed": 409,
        "trash_busy": 409,
        "trash_invalid": 422,
        "preview_required": 409,
        "report_invalid": 422,
        "report_missing": 404,
        "batch_limit_exceeded": 422,
        "items_required": 400,
        "group_ids_required": 400,
        "invalid_keeper": 422,
        "config_invalid": 422,
        "state_invalid": 422,
    }
    assert ERROR_CODES == set(expected)
    assert {code.value: ERROR_HTTP_STATUS[code] for code in ErrorCode} == expected


def test_error_body_shape() -> None:
    body = error_body(ErrorCode.PLAN_CHANGED, "请重新预览", {"digest": DIGEST_A})
    assert body == {
        "detail": {
            "code": "plan_changed",
            "message": "请重新预览",
            "current": {"digest": DIGEST_A},
        }
    }
    assert error_body("report_missing")["detail"] == {
        "code": "report_missing",
        "message": "",
        "current": None,
    }
    with pytest.raises(ValueError):
        error_body("not_a_code")


def test_contract_error_is_value_error_with_http_status() -> None:
    error = ContractError(ErrorCode.REPORT_EXPIRED, "报告已过期")
    assert isinstance(error, ValueError)
    assert error.http_status == 409
    assert error.detail == {
        "code": "report_expired",
        "message": "报告已过期",
        "current": None,
    }
    assert error.body == {"detail": error.detail}


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------


def test_coverage_partitions_are_frozen() -> None:
    assert COVERAGE_PARTITIONS == (
        "nameFilteredOut",
        "sampleOnly",
        "contentCompared",
        "contentCompareFailed",
        "shared",
        "hashSkipped",
        "unprocessed",
    )
    assert COVERAGE_TOTAL_KEY == "sameSizeFiles"


def test_validate_coverage_sums_and_tolerates_optional_metadata() -> None:
    counts = {name: index for index, name in enumerate(COVERAGE_PARTITIONS)}
    counts[COVERAGE_TOTAL_KEY] = sum(range(7))
    counts["futureMetadata"] = "ignored"
    assert coverage_total(counts) == sum(range(7))
    # 不显式传 total 时也必须从 coverage 对象读取并校验，不能 fail-open。
    assert validate_coverage(counts) == sum(range(7))
    assert validate_coverage(counts, same_size_files=sum(range(7))) == sum(range(7))


def test_validate_coverage_requires_total_somewhere() -> None:
    counts = {name: 0 for name in COVERAGE_PARTITIONS}
    with pytest.raises(ContractError) as excinfo:
        validate_coverage(counts)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID

    with pytest.raises(ContractError):
        validate_coverage(dict(counts, **{COVERAGE_TOTAL_KEY: 1}), same_size_files=2)


def test_validate_coverage_rejects_missing_negative_and_bool() -> None:
    good = {name: 0 for name in COVERAGE_PARTITIONS}
    missing = dict(good)
    missing.pop("shared")
    with pytest.raises(ContractError) as excinfo:
        validate_coverage(missing)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID

    negative = dict(good, shared=-1)
    with pytest.raises(ContractError):
        validate_coverage(negative)

    boolean = dict(good, shared=True)
    with pytest.raises(ContractError):
        validate_coverage(boolean)

    with pytest.raises(ContractError) as excinfo:
        validate_coverage(good, same_size_files=1)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


# ---------------------------------------------------------------------------
# 24 小时时效
# ---------------------------------------------------------------------------


def test_report_max_age_is_24_hours() -> None:
    assert REPORT_MAX_AGE_SECONDS == 86400
    assert PLAN_TOKEN_TTL_SECONDS == 1800


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (0, FRESHNESS_FRESH),
        (1, FRESHNESS_FRESH),
        (86399, FRESHNESS_FRESH),
        (86400, FRESHNESS_EXPIRED),
        (86401, FRESHNESS_EXPIRED),
    ],
)
def test_report_freshness_boundary(age: int, expected: str) -> None:
    started_at = (NOW - timedelta(seconds=age)).isoformat(timespec="seconds")
    assert report_freshness(started_at, now=NOW) == expected
    assert report_age_seconds(started_at, now=NOW) == age


def test_report_freshness_just_before_boundary_is_still_fresh() -> None:
    started_at = (NOW - timedelta(seconds=86399, microseconds=999999)).isoformat()
    assert report_freshness(started_at, now=NOW) == FRESHNESS_FRESH
    assert report_age_seconds(started_at, now=NOW) == 86399


def test_report_freshness_just_after_boundary_is_expired() -> None:
    started_at = (NOW - timedelta(seconds=86400, microseconds=1)).isoformat()
    assert report_freshness(started_at, now=NOW) == FRESHNESS_EXPIRED


@pytest.mark.parametrize(
    "started_at",
    [
        None,
        "",
        "not-a-time",
        "2026-01-01T00:00:00",
        "2026-13-01T00:00:00+08:00",
        (NOW + timedelta(seconds=1)).isoformat(timespec="seconds"),
    ],
)
def test_report_freshness_unknown_fails_closed(started_at: object) -> None:
    assert report_freshness(started_at, now=NOW) == FRESHNESS_AGE_UNKNOWN
    assert report_age_seconds(started_at, now=NOW) is None


def test_report_freshness_requires_aware_now() -> None:
    with pytest.raises(ValueError):
        report_freshness("2026-11-29T10:00:00+08:00", now=datetime(2026, 11, 29, 12, 0, 0))
    # startedAt 缺失/非法时也不能静默接受 naive now：时区错误必须立刻暴露。
    with pytest.raises(ValueError):
        report_freshness(None, now=datetime(2026, 11, 29, 12, 0, 0))
    with pytest.raises(ValueError):
        report_age_seconds("", now=datetime(2026, 11, 29, 12, 0, 0))
    with pytest.raises(TypeError):
        report_age_seconds("2026-11-29T10:00:00+08:00", now="x")  # type: ignore[arg-type]


def test_report_freshness_accepts_utc_z_and_offsets() -> None:
    started_utc = (NOW.astimezone(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    assert started_utc.endswith("+00:00")
    assert report_freshness(started_utc.replace("+00:00", "Z"), now=NOW) == FRESHNESS_FRESH
    started_offset = (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
    assert report_freshness(started_offset, now=NOW) == FRESHNESS_FRESH


# ---------------------------------------------------------------------------
# 序列化细节与常量
# ---------------------------------------------------------------------------


def test_kind_constants_are_frozen() -> None:
    assert KIND_REPORT_FINGERPRINT == "report_fingerprint"
    assert KIND_TRASH_FINGERPRINT == "trash_fingerprint"
    assert KIND_PLAN_TOKEN == "plan_token"
    assert KIND_RESTORE_TOKEN == "restore_token"
    assert RESTORE_CONFLICT_MODES == ("skip", "rename")
    assert MAX_TOKEN_GROUPS == 1000
    assert MAX_TOKEN_PATHS == 50000


def test_canonical_json_is_key_sorted_and_compact() -> None:
    assert canonical_json({"b": 1, "a": [2, 3]}) == '{"a":[2,3],"b":1}'
    assert digest_json({"a": 1, "b": 2}) == digest_json({"b": 2, "a": 1})
    assert sha256_digest("x") == sha256_digest(b"x")
    assert len(sha256_digest("x")) == 64


def test_canonical_json_keeps_unicode_deterministic() -> None:
    payload = {"路径": "F:\\照片\\😀.jpg"}
    text = canonical_json(payload)
    assert "照片" in text and "😀" in text
    assert digest_json(payload) == sha256_digest(text)


@pytest.mark.parametrize("bad", [{1: "x"}, {True: "x"}, {None: "x"}, {"a": {1: "x"}}, {"a": [{1: "x"}]}])
def test_canonical_json_rejects_non_string_keys(bad: object) -> None:
    with pytest.raises(ValueError):
        canonical_json(bad)
    with pytest.raises(ValueError):
        digest_json(bad)


@pytest.mark.parametrize("bad", [{"x": 1.5}, {"x": float("nan")}, {"x": [0.1]}, {"x": {}} | {"y": 2.0}])
def test_canonical_json_rejects_floats(bad: object) -> None:
    with pytest.raises(ValueError):
        canonical_json(bad)


@pytest.mark.parametrize("bad", [1.5, "\ud800", b"x", None])
def test_plan_token_create_rejects_invalid_policy_as_contract_error(bad: object) -> None:
    with pytest.raises(ContractError) as excinfo:
        _plan_token(policy=bad)
    assert excinfo.value.code is ErrorCode.PLAN_CHANGED


@pytest.mark.parametrize(
    "overrides",
    [
        {"manifest_signature": 1.5},
        {"manifest_signature": "\ud800"},
        {"on_conflict": 1},
        {"preview_digest": 1.5},
        {"preview_digest": b"x"},
    ],
)
def test_restore_token_create_rejects_invalid_fields_as_contract_error(overrides: dict) -> None:
    with pytest.raises(ContractError) as excinfo:
        _restore_token(**overrides)
    assert excinfo.value.code is ErrorCode.RESTORE_CHANGED


@pytest.mark.parametrize("bad", [1.5, True, "\ud800", None])
def test_protection_create_rejects_invalid_builtin_version(bad: object) -> None:
    with pytest.raises(ContractError) as excinfo:
        _protection(builtin_version=bad)
    assert excinfo.value.code is ErrorCode.CONFIG_INVALID


def test_canonical_json_rejects_circular_reference() -> None:
    payload: dict[str, object] = {}
    payload["self"] = payload
    with pytest.raises(ValueError):
        canonical_json(payload)


def test_validate_coverage_handles_inconsistent_mapping() -> None:
    class Liar(dict):
        def __contains__(self, key: object) -> bool:
            return True

    liar = Liar({name: 0 for name in COVERAGE_PARTITIONS})
    del liar["shared"]
    with pytest.raises(ContractError) as excinfo:
        validate_coverage(liar)
    assert excinfo.value.code is ErrorCode.REPORT_INVALID


def test_documentation_examples_parse() -> None:
    """文档里的 JSON 示例必须能被真实解析器接受，防止示例漂移成不可用值。"""
    import re
    from pathlib import Path

    doc = Path(__file__).resolve().parent.parent / "docs" / "contracts-v0.2.md"
    text = doc.read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)```", text, re.S)
    seen: set[str] = set()
    for block in blocks:
        data = json.loads(block)
        kind = data.get("kind")
        if kind == "report_fingerprint":
            ReportFingerprint.from_dict(data)
        elif kind == "trash_fingerprint":
            TrashFingerprint.from_dict(data)
        elif kind == "plan_token":
            PlanToken.from_dict(data)
        elif kind == "restore_token":
            RestoreToken.from_dict(data)
        elif "schemaVersion" in data and "policySha256" in data:
            ProtectionVersion.from_dict(data)
        else:
            continue
        seen.add(kind or "protection")
    assert {"report_fingerprint", "trash_fingerprint", "plan_token", "restore_token", "protection"} <= seen


def test_contracts_import_boundary() -> None:
    import ast
    from pathlib import Path

    import dupfind.contracts as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
            elif node.level == 1:
                imported.add("." + (node.module or ""))
    allowed = {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
        "hmac",
        "json",
        "ntpath",
        "os",
        "re",
        "types",
        "typing",
        ".safety",
    }
    assert imported <= allowed


def test_contract_objects_are_frozen() -> None:
    from dataclasses import FrozenInstanceError

    fingerprint = _fingerprint()
    with pytest.raises(FrozenInstanceError):
        fingerprint.size = 1  # type: ignore[misc]
    assert isinstance(fingerprint.to_dict()["mtimeNs"], str)


def test_token_digest_changes_when_fields_change() -> None:
    base = _plan_token()
    other = _plan_token(policy="newest")
    assert base.digest != other.digest
    other = _plan_token(previewed_at="2026-11-29T10:06:00+08:00")
    assert base.digest != other.digest
    other = _plan_token(protection=_protection(enabled=False))
    assert base.digest != other.digest


def test_restore_token_digest_changes_when_trash_changes() -> None:
    base = _restore_token()
    other = _restore_token(trash=_trash(allocated_bytes=8192))
    assert base.digest != other.digest
