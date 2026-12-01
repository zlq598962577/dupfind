# dupfind v0.2 共享契约（第 0 批冻结）

> 代码：`dupfind/contracts.py` ｜ 测试：`tests/test_contracts.py`
> 权威来源：工作区计划文档 `IMPLEMENTATION-PLAN.md` §1（仓库外
> `F:\AIWORKSPACE\work\dupfind_md\`）；与 `PLAN-V0.2.md` 的差异见 §14。
> 状态：已冻结。错误码字符串、摘要算法、字段名与 JSON 类型不得再改；
> 新增可选字段或形状变化必须递增 `CONTRACT_VERSION`。

本文件是 M1（扫描覆盖账）、M2（状态与门禁）、M3（隔离区）、M4（结果页与处置）
四条并行工作线的唯一契约。任何模块不得另建同名类、第二套错误码或第二份指纹
算法。`contracts.py` 只依赖 stdlib 与 `safety.canonical`，不引入 FastAPI/Pydantic。

---

## 1. 通用序列化规则

| 规则 | 内容 |
|---|---|
| 字段命名 | JSON 一律 camelCase；Python 属性 snake_case |
| 时间戳 | 普通时间用带时区的 ISO 8601 字符串（如 `2026-11-29T10:00:00+08:00`） |
| 纳秒时间戳 | 字段名以 `Ns` 结尾的值**一律为十进制字符串**，禁止 JSON 数字/浮点/指数。内部为 Python `int`，范围 `[-2^63, 2^63-1]` |
| 摘要 | SHA-256，64 位小写十六进制，**不带** `sha256:` 前缀 |
| 摘要输入 | `canonical_json()`：`sort_keys=True`、`separators=(",", ":")`、`ensure_ascii=False`，UTF-8；只允许 dict/list/str/int/bool/null，键必须是字符串，**拒绝 float**（`-0.0`、精度与跨版本表示都会让摘要不稳定；JSON 还会把 `{1:"x"}` 与 `{"1":"x"}` 序列化成同一串） |
| 整数 | 必须是非 `bool` 的 `int`；浮点、字符串数字、`True/False` 一律拒绝。非纳秒整数（计数/大小/组号）范围 `0..2^53-1`（JS 安全整数）；纳秒为有符号 int64 字符串 |
| 布尔 | 必须是 JSON 布尔，`0/1` 拒绝 |
| 路径 | 见 §11；入参必须已是规范写法，解析器不替调用方纠正大小写/分隔符 |
| 未知字段 | 五类契约对象（含两个 Fingerprint）一律拒绝；报告文档（`load_report`）与作为报告内容的 coverage 容忍并忽略 |

`ns_to_json(int) -> str` / `ns_from_json(str) -> int` 是唯一的转换入口。
`ns_from_json` 只接受 `^(0|-?[1-9][0-9]*)$`：拒绝 `+1`、`007`、`-0`、`1.0`、`1e9`、
前后空格；超过 20 字符先拒绝，再做整数范围校验。`ns_to_json` 同样只接受
有符号 int64，且 `bool` 会被当作非法整数拒绝。

---

## 2. ReportFingerprint

报告文件身份。由 M2 的 `load_report_snapshot` 用 `stat → read → stat` 生成：
两次 stat 的 `size/mtimeNs` 必须一致，否则报告正在被改写（`report_changing`）。

### 2.1 字段

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `kind` | string | 是 | 固定 `"report_fingerprint"` |
| `path` | string | 是 | 报告 JSON 的绝对盘符路径；身份键为 `normcase(abspath(path))` |
| `size` | int | 是 | 报告文件字节数，`>= 0` |
| `mtimeNs` | **string** | 是 | 报告文件的 `st_mtime_ns`，十进制字符串 |
| `scanStartedAt` | string \| null | 是（键必须存在） | 报告 `scan.startedAt` 原样字符串；可空、可为空串或 ≤1024 字符的非法值；超长视为报告格式错误。非法/空值只影响时效判定（age_unknown），不阻止查看，见 §9 |
| `sha256` | string | 否 | 报告文件内容的 SHA-256；默认只对 `size <= 64 MiB` 计算 |

### 2.2 不变量

1. `path` 是本地盘符绝对路径（`F:\...`），不是 UNC、不是 `\\?\` 前缀、无 `..`。
2. `mtimeNs` 在 JSON 中永远是字符串；`int` 只存在于 Python 内存。
3. `same_as()` 比较身份键、`size`、`mtimeNs`、`scanStartedAt`、`sha256`（全部字段）；
   仅大小写差异会被 `normcase` 归一；含 `.`/`..` 段的路径在语法层直接
   `report_invalid`，不做折叠。
4. `scanStartedAt` 值为 null、空串、≤1024 字符的非法字符串或未来时间都不阻止
   构造指纹（否则用户连结果都看不到）；但 `report_freshness()` 会返回
   `age_unknown`，清理入口必须关闭。超过 1024 字符的字段值视为报告格式错误。
5. `sha256` 只用于额外确认；是否计算由 M2 按 64 MiB 阈值决定，契约不强制。
   `> 64 MiB` 的报告没有 `sha256`，只能靠 `size + mtimeNs` 识别；同大小、同
   mtime 的整份替换检测不到。这是已知残余风险，M2 若需要更强保证，可对大报告
   也计算 sha256（字段已支持）。

### 2.3 JSON 示例

```json
{
  "kind": "report_fingerprint",
  "path": "F:\\reports\\dupfind-report.json",
  "size": 1048576,
  "mtimeNs": "1764512345678901234",
  "scanStartedAt": "2026-11-29T10:00:00+08:00",
  "sha256": "b1946ac92492d2347c6235b4d2611184b1946ac92492d2347c6235b4d2611184"
}
```

---

## 3. TrashFingerprint

隔离区状态指纹。必须对**完整文件系统枚举**计算，不能按 manifest 汇总：
未登记文件、manifest 已 purge 的文件也会被 `empty` 删除。枚举被上限截断时
`truncated=true`，此时只允许查看，不允许签发还原令牌或清空。

### 3.1 字段

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `kind` | string | 是 | 固定 `"trash_fingerprint"` |
| `path` | string | 是 | 隔离区绝对盘符路径；比较用 `safety.canonical` |
| `fileCount` | int | 是 | payload 文件数（不含 marker/manifest） |
| `bytes` | int | 是 | payload 的物理占用合计；调用方（M3）必须按物理身份去重后传入 `allocated_bytes`（allocated 不可知时回退 `st_size`），与 `EmptyStats.scanned_allocated_bytes` 同口径；不是逻辑大小，也不是「可释放量」 |
| `manifestCount` | int | 是 | **逻辑批次**数：快照或 journal-only 各算一批；同一批的快照 + journal 合并为一行。用户可见的「批次数」就是它 |
| `latestManifestMtimeNs` | string \| null | 是（键必须存在） | 逻辑批次的最新 `mtimeNs`（快照与 journal 取较新值）；`manifestCount==0` 时必须为 `null`，反之必须有值 |
| `skippedLinks` | int | 是 | 枚举时跳过的 reparse point/junction 数 |
| `keepManifests` | bool | 是 | 预览/执行时是否保留 manifest（镜像 `EmptyOptions.keep_manifests`） |
| `payloadSha256` | string | 是 | §4.2 payload 摘要 |
| `manifestsSha256` | string | 是 | §4.3 manifest 摘要 |
| `markerSha256` | string | 是 | `.dupfind-trash.json` 原始字节的 SHA-256；marker 缺失/不可读时**不得**生成指纹 |
| `truncated` | bool | 是 | 枚举是否被上限截断 |

### 3.2 不变量

1. `manifestCount == 0` 与 `latestManifestMtimeNs is None` 互为充要条件。
2. `fileCount/bytes/manifestCount/skippedLinks` 均 `>= 0`。
3. `payloadSha256`、`manifestsSha256`、`markerSha256` 必须是 64 位小写十六进制。
4. `truncated` **不参与** payload/manifest 摘要（同一份已枚举内容被截断时，
   两个摘要保持不变，便于判断是否是同一批文件）；但它参与
   `RestoreToken.digest`（令牌必须绑定该安全标志）。
5. `same_as()` 比较 `canonical(path)` 与全部字段；**任一侧 `truncated=true`
   都直接返回 false**：枚举不完整时，即使摘要相同也可能漏掉未枚举的文件，
   不能据此执行还原/清空。`same_identity()` 只比较 `path` + `markerSha256` +
   `truncated`，供还原令牌使用（无关批次的 payload 变化不应阻止恢复）。
6. 空隔离区也必须能生成指纹：`payloadSha256 = manifestsSha256 = SHA-256("[]")`
   （`4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945`）。
7. `bytes` 是调用方按物理身份去重后的物理占用，与
   `EmptyStats.scanned_allocated_bytes` 同口径，避免「承诺 40GB、实际只释放
   2GB」的硬链接虚报；`create` 只接收 `allocated_bytes`，不自行去重。
8. `stat` 失败的文件不得用 0 伪造一行：枚举不完整时 M3 必须置
   `truncated=true` 并拒绝签发令牌。marker 缺失/损坏的旧隔离区必须先
   `--adopt` 写入合法 marker，才有资格生成指纹。

### 3.3 构造入口

```python
TrashFingerprint.create(
    path=...,
    payload=list[PayloadEntry] | tuple[PayloadEntry, ...],
    manifests=list[ManifestEntry] | tuple[ManifestEntry, ...],   # 每个逻辑批次一行（快照+journal 合并）
    marker_sha256=...,       # sha256_digest(marker_bytes)
    allocated_bytes=...,
    skipped_links=0,
    keep_manifests=True,
    truncated=False,
)
```

`create` 自动计算 `fileCount/manifestCount/latestManifestMtimeNs` 与两个摘要，
调用方不得自行拼装这三个摘要。

### 3.4 JSON 示例

```json
{
  "kind": "trash_fingerprint",
  "path": "F:\\_dupfind_trash",
  "fileCount": 12,
  "bytes": 12582912,
  "manifestCount": 2,
  "latestManifestMtimeNs": "1764512400000000000",
  "skippedLinks": 0,
  "keepManifests": true,
  "payloadSha256": "0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c",
  "manifestsSha256": "9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d",
  "markerSha256": "4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e",
  "truncated": false
}
```

---

## 4. 摘要算法（v1 冻结）

### 4.1 令牌 digest

`digest = SHA-256(canonical_json(payload))`，`payload` 是对象 `to_dict()` 去掉
`digest` 本身后的完整对象，**包含嵌套的 Fingerprint/ProtectionVersion**。
因此改动报告指纹、保护版本、策略、keeper、路径顺序、时间戳都会让 digest 变化，
`PlanToken.from_dict` 返回 `plan_changed`，`RestoreToken.from_dict` 返回
`restore_changed`。

`previewedAt` / `issuedAt` 由 `create` 与 `from_dict` 统一折算为 **UTC 秒级**
ISO 后再计算 digest：同一个时刻的 `datetime`、其 `isoformat()`、`+08:00` 与
`Z` 写法必须得到同一个摘要，否则重试/不同入口会被误判为令牌变化。客户端
必须原样回传令牌，不要自行改写时间戳拼写。

**digest 不是签名/MAC**：算法公开，能访问 loopback API 的攻击者可以重算。
真正的安全边界是：服务端 `PreparedPlan`/`PreparedRestore` 存储 + `TrashLock`
内重算指纹与签名 + Host/Origin/JSON/header 门禁。禁止「只校验 digest 就执行」。

### 4.2 payload 摘要

行结构（`PayloadEntry`）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `relpath` | string | 相对隔离区根的路径；反斜杠；无盘符、无 `..` |
| `size` | int | 逻辑大小 |
| `mtimeNs` | string（内部 int） | 文件 `st_mtime_ns` |
| `nlink` | int | 硬链接数，`>= 1` |
| `identity` | string | 稳定物理身份；如 fileId 十六进制或 `dev:ino` 回退值 |

排序键：`(relpath, size, mtimeNs, nlink, identity)`。
摘要输入是按上述顺序排列的 JSON 数组，每行键为
`{"relpath","size","mtimeNs","nlink","identity"}`（`mtimeNs` 为字符串）。
同一 `relpath`（精确字符串）出现两次即拒绝。

**不使用 Unicode casefold**：`casefold()` 会把 `ß→ss`、`İ→i̇` 等不同文件名
折叠成同一个键，而 NTFS 把它们视为不同文件；误判重复会让整个隔离区无法生成
指纹。NTFS 枚举每个文件只给出一种写法，精确字符串去重足够。

### 4.3 manifest 摘要

行结构（`ManifestEntry`）是一个**逻辑 manifest**：`path`（快照的绝对盘符路径；
journal-only 时用去掉 `.journal` 的快照名）、`size`（快照 + journal 字节和）、
`mtimeNs`（两者较新值）。

排序键：`(normcase(abspath(path)), size, mtimeNs)`。
摘要输入每行键为 `{"path","size","mtimeNs"}`，其中 `path` 使用规范化后的键
（仅大小写差异被归一；含 `.`/`..` 段的路径在语法层被拒绝，不做折叠）。journal 是崩溃恢复的
权威动作来源，必须与快照合并计入，不能只看快照。

作用域：

- `TrashFingerprint.manifestsSha256` 覆盖隔离区的**完整枚举**；
- `RestoreToken.manifestSignature` 只覆盖**本次还原预览实际选中的 manifest
  子集**（M3 应把快照与 journal 合并成一个逻辑行：path=快照路径、
  size=快照+journal 字节、mtimeNs=两者较新值；journal-only 记录也要计入）。
  两者都复用 `manifests_digest()`，调用方决定传入哪些行。

**已知残余风险**：签名只绑定 `path + size + mtimeNs`，不包含 manifest 内容
摘要。能改写 manifest 并用 `SetFileTime` 保持 size/mtime 的本地攻击者不在本
契约的防篡改边界内；边界是服务端 `PreparedRestore` + `TrashLock` 内重算 +
本地可信文件系统。需要更强保证时，M3 必须先升级契约（加内容摘要字段）。

### 4.4 marker 摘要

`markerSha256 = SHA-256(原始字节)`，不解析、不重排。marker 的 `createdAt` 等
字段变化也会被检测到。

---

## 5. PlanToken

处置计划令牌。预览时服务端把完整 `PreparedPlan` 存在内存，返回本对象；
`apply` 只能执行同一个对象。任何 keeper/策略/保护版本/报告身份变化都必须
`plan_changed`，不允许「拿旧计划执行新选择」。

### 5.1 字段

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `version` | int | 是 | 固定 `1`（`CONTRACT_VERSION`） |
| `kind` | string | 是 | 固定 `"plan_token"` |
| `report` | ReportFingerprint | 是 | 报告身份 |
| `protection` | ProtectionVersion | 是 | 保护策略版本 |
| `policy` | string | 是 | 保留策略标识；小写标识符，令牌中只会出现 `shortest` / `newest`。CLI 的 `ask` 模式在构建计划时已折算为 `shortest`，不会进令牌。影响计划的其它选项（trash、minSavings、verifyContent）由服务端 `PreparedPlan` 绑定；若需要让令牌也覆盖它们，应使用能唯一代表完整策略的标识 |
| `items` | array | 是 | 逐组用户选择，按 `groupId` 严格升序、唯一 |
| `groups` | array | 是 | 解析后的完整计划；与 `items` 的 groupId 一一对应、同序 |
| `previewedAt` | string | 是 | 预览时刻；`create` 与 `from_dict` 都折算为 UTC 秒级 ISO 8601 后计算 digest；客户端必须原样回传令牌 |
| `digest` | string | 是 | §4.1 |

`items[]`：

| 字段 | 类型 | 含义 |
|---|---|---|
| `groupId` | int | 组号，`>= 1` |
| `keepPath` | string | 用户选择（或推荐）的保留文件绝对路径 |
| `removePaths` | string[] \| null | 单文件操作：只移走这些路径所在的物理簇，缺省（`null`）= 整组处置（保留簇之外全部移走） |

`groups[]`：

| 字段 | 类型 | 含义 |
|---|---|---|
| `groupId` | int | 组号 |
| `keepPaths` | string[] | 保留物理簇的全部路径；按 `normcase(abspath)` 升序、唯一 |
| `removals` | string[] | 将移动的文件路径；按 `normcase(abspath)` 升序、唯一 |
| `skipped` | string \| null | `null` = 可执行；非空 = 该组被跳过的原因（人话/稳定码） |

### 5.2 不变量

1. `items` 与 `groups` 的 groupId 集合、顺序完全一致，数量 `1..1000`。
2. 可执行组（`skipped == null`）：`keepPaths` 与 `removals` 均非空；
   `items[].keepPath` 必须属于该组 `keepPaths`（按 `normcase(abspath)` 比较）。
3. 被跳过组（`skipped != null`）：`keepPaths` 与 `removals` 必须为空；
   `items[].keepPath` 仍保留用户原始选择，用于审计。
   **本批 M2-4 只对可执行组签发条目**（`skipped` 恒为 `null`）：被跳过的组
   在预览响应 `skippedByReason`/`skipped` 里给出，不随令牌留存（见 §13.1）。
   契约允许 `skipped != null`，留给需要审计跳过原因的场景，但当前实现不产生。
4. `keepPaths` 与 `removals` 在**整份令牌**内不得出现同一路径（按
   `normcase(abspath)`）。这只是字符串级去重：junction/8.3/硬链接别名是
   **物理身份**问题，必须由 `resolve_group_plan`/apply 在执行层用
   `safety.canonical` + 报告 `fileId` 去重（见 §11/§14）；令牌层不 realpath。
5. `PlanGroup` 构造会把 `keepPaths`/`removals` 规整为按 `normcase(abspath)`
   升序（M4 可按报告顺序构造）；`PlanGroup.from_dict`/`PlanToken.from_dict`
   对 wire 乱序/重复直接拒绝；`PlanToken.create` 负责整体排序与摘要。
   令牌路径键**不**解析 junction/短名，解析不依赖 live 文件系统。
6. `digest` 不匹配 → `plan_changed`。`previewedAt` 只做格式校验；
   30 分钟 TTL 由 gate 层执行（`PLAN_TOKEN_TTL_SECONDS = 1800`）。
7. `1000/50000`（组/路径）只是防滥用的硬上限；业务上的「一次最多 100 组」
   由 gate 层返回 `batch_limit_exceeded`。

### 5.3 JSON 示例

```json
{
  "version": 1,
  "kind": "plan_token",
  "report": {
    "kind": "report_fingerprint",
    "path": "F:\\reports\\dupfind-report.json",
    "size": 1048576,
    "mtimeNs": "1764512345678901234",
    "scanStartedAt": "2026-11-29T10:00:00+08:00"
  },
  "protection": {
    "schemaVersion": 1,
    "enabled": true,
    "policySha256": "8d898d898d898d898d898d898d898d898d898d898d898d898d898d898d898d89",
    "builtinVersion": 1
  },
  "policy": "shortest",
  "items": [
    {"groupId": 1, "keepPath": "F:\\photos\\a.jpg"},
    {"groupId": 2, "keepPath": "F:\\docs\\b.docx"}
  ],
  "groups": [
    {
      "groupId": 1,
      "keepPaths": ["F:\\photos\\a.jpg"],
      "removals": ["F:\\backup\\a.jpg"],
      "skipped": null
    },
    {
      "groupId": 2,
      "keepPaths": [],
      "removals": [],
      "skipped": "受保护路径"
    }
  ],
  "previewedAt": "2026-11-29T02:05:00+00:00",
  "digest": "e071f1eb1e1f12e8d99addb38ddd52d3df5f835c8bb4c04ed4c75c28f902ced2"
}
```


---

## 6. RestoreToken

还原令牌。预览时服务端保存预览结果，执行时先 claim `TrashLock`，锁内重新
枚举隔离区、重算指纹与 manifest 签名，再与令牌比对；任何变化 →
`restore_changed`。

### 6.1 字段

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `version` | int | 是 | 固定 `1` |
| `kind` | string | 是 | 固定 `"restore_token"` |
| `report` | ReportFingerprint | 是 | 报告身份（**不允许 null**，见 §14 第 3 条） |
| `trash` | TrashFingerprint | 是 | 隔离区状态 |
| `manifestSignature` | string | 是 | §4.3 的 manifest 摘要 |
| `onConflict` | string | 是 | `"skip"` 或 `"rename"`；Web 不提供 `overwrite` |
| `effectiveGroupIds` | int[] | 是 | 预览实际覆盖的组；严格升序、唯一、非空、`1..1000` |
| `previewDigest` | string | 是 | 预览载荷的 SHA-256（M2 用 `digest_json` 计算） |
| `issuedAt` | string | 是 | 签发时刻；`create` 与 `from_dict` 都折算为 UTC 秒级 ISO 8601 后计算 digest；客户端必须原样回传令牌 |
| `digest` | string | 是 | §4.1，覆盖上述全部字段与嵌套对象 |

### 6.2 不变量

1. `trash.truncated` 必须为 `false`；截断的枚举不能签发或执行还原令牌。
2. 执行请求的 `groupIds` 必须与 `effectiveGroupIds` **完全一致**（集合相等，
   排序规范化后比较）；不得在服务端重新推导出另一组 id。
3. 锁内重算：`trash.same_identity(当前指纹)` 且 `manifestSignature` 相等，否则
   `restore_changed`。还原只比较隔离区身份（`path` + `markerSha256` +
   `truncated`）与本次选中的 manifest 签名；`payloadSha256`/计数属于清空口径，
   无关批次新增文件不应阻止恢复。清空/清空预览才使用完整 `same_as`。
4. `onConflict` 只允许 `skip` / `rename`；`rename` 也必须走
   `move_file_no_replace`，不得回退到覆盖式移动。
5. `report` 用于把还原结果回填到正确的报告；相对路径、缺失报告一律拒绝。
6. `previewDigest` 绑定用户看到的预览数字；M2 计算时应剔除易变字段
   （任务进度、耗时），只保留决定「会动哪些文件」的字段。

### 6.3 JSON 示例

```json
{
  "version": 1,
  "kind": "restore_token",
  "report": {
    "kind": "report_fingerprint",
    "path": "F:\\reports\\dupfind-report.json",
    "size": 1048576,
    "mtimeNs": "1764512345678901234",
    "scanStartedAt": "2026-11-29T10:00:00+08:00"
  },
  "trash": {
    "kind": "trash_fingerprint",
    "path": "F:\\_dupfind_trash",
    "fileCount": 12,
    "bytes": 12582912,
    "manifestCount": 2,
    "latestManifestMtimeNs": "1764512400000000000",
    "skippedLinks": 0,
    "keepManifests": true,
    "payloadSha256": "0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c0f8c",
    "manifestsSha256": "9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d9a3d",
    "markerSha256": "4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e4c2e",
    "truncated": false
  },
  "manifestSignature": "7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a7b1a",
  "onConflict": "skip",
  "effectiveGroupIds": [1, 2],
  "previewDigest": "e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6e5f6",
  "issuedAt": "2026-11-29T02:06:00+00:00",
  "digest": "ed7a0e8453bd525637b1931274ffec5e91a6d18d2d80a65955afa790debe3e32"
}
```


---

## 7. ProtectionVersion

保护策略版本。只用于判断「保护策略是否变化」，不承载策略内容本身。

| 字段 | 类型 | 必填 | 含义 |
|---|---|---|---|
| `schemaVersion` | int | 是 | 固定 `1`（`PROTECTION_SCHEMA_VERSION`） |
| `enabled` | bool | 是 | 软保护是否启用 |
| `policySha256` | string | 是 | 有效策略摘要，见下 |
| `builtinVersion` | int | 是 | 内置默认策略版本，`>= 1` |

`policySha256` 的输入（经 `canonical_json` 后 SHA-256）：

```json
{
  "builtinVersion": 1,
  "exempt": ["f:\\appdata\\local\\exempt"],
  "scanSkip": ["f:\\temp"],
  "soft": ["f:\\appdata\\local", "f:\\windows"]
}
```

- 三个路径列表先逐项 `normcase(normpath(abspath(path)))`（纯路径键，**不**
  解析 junction/8.3 短名），去重、排序；相对路径/UNC 直接 `config_invalid`。
  摘要只描述「配置写了什么」；真正的保护判定在执行层用 `safety.canonical`
  做，不能让 junction 布局变化导致同一配置在预览/执行间 409。
- **不含**时间戳、配置文件名、进程信息。
- **不含** `enabled`：启用/停用由字段本身比较；`policySha256` 只描述策略内容。
- **不含** `[reference] dirs`：基准目录不是保护（不改变「哪些文件不能被移动」），
  只决定组内保留谁；把它放进摘要会让「改基准目录」被误判为保护范围变化而
  让未执行的预览 409。执行一致性由 `plan_from_token` 重跑 `plan_group` 保证。
- 变化 `soft/scanSkip/exempt/builtinVersion` 中任一项都必须改变 `policySha256`；
  否则重启后旧令牌会被误判为有效。
- 必须用 `ProtectionVersion.create()` 计算策略摘要；直接构造只能用于解析
  已有 wire 值，不得自行拼一个与内容不一致的 `policySha256`。

### 7.1 JSON 示例

```json
{
  "schemaVersion": 1,
  "enabled": true,
  "policySha256": "8d898d898d898d898d898d898d898d898d898d898d898d898d898d898d898d89",
  "builtinVersion": 1
}
```

---

## 8. coverage 七分区

扫描报告的 `scan.coverage` 必须是**文件级互斥分区**：

| 分区 | 含义 |
|---|---|
| `nameFilteredOut` | 同大小，但文件名规则未命中，未做内容比对 |
| `sampleOnly` | 只做了头尾采样，未做全量比对（采样摘要唯一，没有伙伴进入哈希） |
| `contentCompared` | 完成全量内容比对（**相同或不同都算**；见下方口径说明） |
| `contentCompareFailed` | 内容比对读取失败（`PermissionError`/`OSError`） |
| `shared` | 硬链接（同一物理文件；`--no-hash` 下不算物理身份，记 `hashSkipped`） |
| `hashSkipped` | 用户选择跳过哈希（`--no-hash` 且组被完整处理） |
| `unprocessed` | 扫描未完成/取消，或进了候选组但未打标签（余数兜底） |

口径说明（M1-2 冻结）：

- **`contentCompared` 含「比对完成但内容不同」**。七分区里没有「比对过但不同」的
  独立分区；若只统计「确认相同」，普通扫描中大量「同大小、名字像、内容不同」的
  文件将无处可落、只能塞进 `unprocessed`，让覆盖账严重失真。因此这里的语义是
  **「完成全量内容比对」**，相同与否都是「已比对」。
- **`sameSizeFiles` 只统计「所在 size 桶成员数 ≥ 2」的文件**（按路径计数，硬链接
  多条路径各算一个）。独一份大小的文件不可能成组，不属于覆盖账；`partial` 报告的
  `sameSizeFiles` 只是「已发现部分」，不是全卷。
- **`partial` 优先于 `hashSkipped`**：扫描/校验被取消时，未跑完的候选组一律记
  `unprocessed`，与 `--no-hash` 无关；`hashSkipped` 只用于「`--no-hash` 且组被完整
  处理」。
- **`unstable` 不是独立分区**：不稳定文件可能计入 `contentCompared`。
- **`shared` 依赖 `file_identity`**：拿不到 FileId 时退回路径，两个身份未知的文件
  会被判成 `contentCompared` 而非 `shared`（best-effort）。

不变量：七项均为 `>= 0` 的整数，且

```text
sum(七项) == scan.coverage.sameSizeFiles
```

`validate_coverage(counts, same_size_files=...)` 是唯一校验入口，失败返回
`report_invalid`。总数从 `counts[COVERAGE_TOTAL_KEY]` 自动读取，也可显式传入；
两者都有时必须相等；**都没有时拒绝**（不能只校验七项就放过，否则 M1 少写一个
分区也发现不了）。未知键按可选元数据容忍（报告 v1 只加可选字段）；
`coverage_total(counts)` 只累加七个已知分区。

```json
{
  "sameSizeFiles": 21,
  "nameFilteredOut": 15,
  "sampleOnly": 1,
  "contentCompared": 3,
  "contentCompareFailed": 0,
  "shared": 1,
  "hashSkipped": 0,
  "unprocessed": 1
}
```

---

## 9. 报告时效

- `REPORT_MAX_AGE_SECONDS = 86400`。有效窗口是
  `[scanStartedAt, scanStartedAt + 86400)`：**恰好 86400 秒即过期**。
- `report_freshness(started_at, now=...)` 返回三态：
  - `fresh`：在窗口内；
  - `expired`：`age >= 86400`；
  - `age_unknown`：缺失、空串、非法 ISO、无时区（naive）、未来时间。
    `scanStartedAt` 是报告外部数据，空串/≤1024 字符的非法值仍可构造指纹供查看；
    超过 1024 字符视为报告格式错误。
- `age_unknown` 与 `expired` 都必须 fail-closed：结果页仍可查看、覆盖账仍可看，
  但清理/处置入口关闭；`capabilities.reason` 直接使用 `age_unknown` / `expired`。
- `report_age_seconds()` 对同一输入返回截断到整数秒的年龄，未知返回 `None`。
- `now` 必须带时区；传入 naive `datetime` 是编程错误，抛 `ValueError`。
- 服务器时钟回拨造成 `startedAt` 在未来时，不做容差补偿，直接 `age_unknown`
  —— 宁可要求重扫，也不拿时间可疑的报告清理文件。

---

## 10. 统一错误码与错误体

错误体固定为：

```json
{
  "detail": {
    "code": "plan_changed",
    "message": "计划已变化，请重新预览",
    "current": null
  }
}
```

`current` 键始终存在；不适用时为 `null`，适用时放当前指纹/摘要等可序列化值。
`error_body()` 与 `ContractError.detail` / `.body` 产出同一形状。

| 错误码 | HTTP | 触发场景 | 前端动作 |
|---|---|---|---|
| `report_changed` | 409 | 报告 `path/size/mtimeNs/scanStartedAt` 变化 | 重新加载/重扫 |
| `report_changing` | 409 | 两次 stat 不一致，报告正在被改写 | 稍后重试 |
| `report_partial` | 409 | 报告 `scan.partial=true` | 只读，禁止清理 |
| `report_expired` | 409 | 超过 24h，或 `age_unknown` | 重扫后清理 |
| `plan_changed` | 409 | 计划令牌字段/摘要变化、keeper/策略/保护版本变化 | 重新预览 |
| `restore_changed` | 409 | 隔离区指纹/manifest 签名/令牌变化 | 重新预览还原 |
| `trash_changed` | 409 | 隔离区枚举结果与预览不同 | 重新预览/清空 |
| `trash_busy` | 409 | 同一隔离区已有任务持有 `TrashLock` | 等待或取消 |
| `trash_invalid` | 422 | 目录不是合法 dupfind 隔离区（marker/schema 不合法） | 选择正确目录 |
| `preview_required` | 409 | 未先预览就执行 | 先预览 |
| `report_invalid` | 422 | 报告/指纹/coverage 格式非法 | 重新扫描/选择报告 |
| `report_missing` | 404 | 报告文件不存在 | 选择其它结果 |
| `batch_limit_exceeded` | 422 | 超过一次 100 组等业务上限 | 减少选择 |
| `items_required` | 400 | 请求没有 `items` | 选择要清理的组 |
| `group_ids_required` | 400 | 还原缺少显式 `groupIds` | 重新预览 |
| `invalid_keeper` | 422 | 用户选择的 keeper 受保护/在隔离区/已变化 | 改选保留项 |
| `config_invalid` | 422 | 配置文件/保护策略非法 | 修复配置 |
| `state_invalid` | 422 | 手动状态的目标值非法（只允许 `ignored`/`pending`） | 用合法目标值重试 |

`trash_busy` / `trash_invalid` 是计划错误码列表之外的补充：现有代码已经抛出
`TrashBusy` / `TrashError`，必须有稳定的机器码，不能让前端解析中文文本。

`state_invalid` 是 v0.2 P2 追加（§12.4 只允许追加，既有 17 个码与映射不变）：
`POST /api/report/state` 原先对非法目标值返回裸 400 字符串 detail，前端只能
显示「请求失败（400）」；改用契约错误体后与其它端点一致。语义见 §13.2。

---

## 11. 路径规则

所有契约路径（报告、隔离区、keeper、removals、manifest、策略目录）必须：

1. 是本地盘符绝对路径（`F:\...`），盘符为 `[A-Za-z]:`；
2. 使用反斜杠，不接受 `/`；
3. 不以 `\\`（UNC）、`\\?\`、`\\.\` 开头；
4. 不含 `.` / `..` 段、空段、尾随空格或点的段；
5. 段内不含 `<>:"|?*` 与 C0/C1/DEL 控制字符；单段 `<= 255` 字符，总长 `<= 32767`；
6. 段名不是 Windows 保留设备名（`CON/PRN/AUX/NUL/COM1-9/LPT1-9`，带扩展名也算）。
   这是保守的经典 DOS 设备名清单，不探测 OS 设备语义（`CONIN$`/`CLOCK$` 等
   未列入；个别 Windows 版本允许把 `CON` 当普通文件）。真正的设备/越界防护
   在执行层的 `long_path`/`validate_source_path`；此处拒绝只是 fail-closed。
7. 不能是盘符根（`F:\`）本身（文件/隔离区目录都必须有名字）。

三类路径身份：

- `report_path_key(path) = normcase(abspath(path))`：报告、令牌内路径、保护
  策略的**声明身份**；纯字符串运算、不访问文件系统。M2/M3/M4 统一用它比较
  报告路径，不得各自 `normpath`。
- `safety.canonical(path)`：隔离区**物理身份**（`TrashFingerprint.same_as`）
  与执行层的保护/越界判定；解析 8.3 短名、junction、大小写。
- 令牌解析不得调用 `canonical`：否则 junction/短名布局变化会让未篡改的令牌
  失效；令牌只保证「签发时看到的那组路径」不变，实时安全判定仍在执行层。

令牌里的路径**不**要求文件当前存在（预览后文件可能被删除），存在性检查在
预览/执行的 live 校验里做，不在 `from_dict` 里做。

---

## 12. 兼容性规则

1. **报告 v1**：`version` 保持 `1`，只允许新增**可选**字段。读取端必须容忍
   未知字段；旧报告缺 `scan.coverage` 时显示「旧结果没有覆盖记录」，绝不补 0。
2. **契约对象**：五类对象的 `from_dict` 一律拒绝未知字段（它们会嵌进令牌授权
   还原/清空或决定计划；未知字段可能是新增的安全标志，静默忽略等于按不完整的
   理解执行。形状变化必须递增 `version`/`schemaVersion`）。
3. **报告文档 / coverage**：`load_report` 对未知字段继续容忍并忽略（报告 v1
   规则）；coverage 对象里的未知键视为可选元数据，不参与七分区求和。
   **注意**：`coverage` 的七分区是**语义分区**——新增一个**计入** `sameSizeFiles`
   的分区会让旧读取端因「七项和 < sameSizeFiles」拒绝整份报告。因此新增语义
   分区必须递增 `REPORT_VERSION`；只有纯元数据键才能作为未知字段被容忍。
4. **错误码**：字符串值永久冻结；新增码只能追加，不能改旧值。
5. **摘要算法**：v1 固定 SHA-256 + canonical JSON；算法变化必须递增
   `CONTRACT_VERSION`，旧令牌不得被新语义接受。
6. **`mtimeNs`**：永远是十进制字符串；任何接受 JSON 数字的宽松解析都视为缺陷。
7. **字段名/类型**：`ContractError` 是唯一校验异常；HTTP 层按
   `ERROR_HTTP_STATUS` 映射，不得自建第二份映射。
8. **摘要稳定性边界**：路径键使用 `os.path.normcase`（Windows 语义，底层是
   Python 的 Unicode 基线）。令牌只在 30 分钟内同进程/同版本使用，不承诺跨
   Python 大版本复用持久摘要；安装包固定 3.12。报告/隔离区指纹每次预览都
   重新计算，不做长期持久化比较。

---

## 13. M1–M4 可依赖的接口

### M1（扫描覆盖账）

- `COVERAGE_PARTITIONS`、`COVERAGE_TOTAL_KEY`
- `coverage_total(counts)`、`validate_coverage(counts, same_size_files=...)`
- `ErrorCode.REPORT_INVALID`

### M2（报告快照/指纹/门禁/时效）

- `ReportFingerprint`（构造 + `to_dict/from_dict/same_as/path_key`）
- `report_path_key`、`REPORT_SHA256_MAX_BYTES`
- `REPORT_MAX_AGE_SECONDS`、`FRESHNESS_*`、`report_age_seconds`、`report_freshness`
- `ErrorCode`、`ERROR_HTTP_STATUS`、`ERROR_CODES`、`error_body`、`ContractError`
- `ns_to_json`、`ns_from_json`、`canonical_json`、`digest_json`、`sha256_digest`

### M3（隔离区枚举/还原/清空）

- `TrashFingerprint`（`create` + `to_dict/from_dict/same_as/same_identity`）
- `PayloadEntry`、`ManifestEntry`、`payload_digest`、`manifests_digest`
- `sha256_digest`（marker 原始字节）
- `RestoreToken`（`create` + `to_dict/from_dict`）、`RESTORE_CONFLICT_MODES`
- `ErrorCode.TRASH_CHANGED / TRASH_BUSY / TRASH_INVALID / RESTORE_CHANGED`

### M4（结果页/预览/处置计划）

- `PlanToken`（`create` + `to_dict/from_dict`）、`PlanItem`、`PlanGroup`
  （直接构造，构造会规整路径顺序；`from_dict` 校验 wire 顺序）
- `ProtectionVersion`（`create` + `to_dict/from_dict/same_as`）
- `PlanToken.create` 负责排序与摘要；M4 只构造 `items/groups`，不得自算 digest。
- `PlanToken.groups[].skipped` 是**每组**的跳过原因；逐文件 live 校验结果放在
  服务端 `PreparedPlan`，执行前重新校验，不写进令牌。
- 契约层只校验路径**语法**与令牌内一致性；keeper 是否受保护、是否在隔离区、
  物理簇是否完整，必须由 `resolve_group_plan`/apply 在执行层用
  `protected_reason`、`safety.canonical` 与报告 `fileId` 判定（失败返回
  `invalid_keeper` 并跳过该组），不得只看令牌就移动文件。

#### 13.1 计划令牌的服务端落地（M2-4，2026-11-29）

`dupfind/web/plan.py` + `dupfind/web/gate.py:PreparedPlan` 实现上述约定：

| 阶段 | 行为 |
|---|---|
| `/api/apply/preview` | 一次读盘得到 `(snapshot, document)`；`build_plan` 后用 `build_plan_token` 冻结令牌，连同执行上下文（隔离区、最小可节省、内容复核、忽略清单快照、预览时已处置组）存进 `PreparedPlanStore`，返回 `planId` + `planToken`。可执行组为 0 时不签发令牌。 |
| `/api/apply` | 只接受 `{planId, planToken, confirm}`。校验顺序：令牌存在 → `PlanToken.from_dict` → 与服务端保存的 `to_dict()` 全等 → 报告指纹 `same_as` → 24h 时效 → `partial` → `ProtectionVersion.same_as` → 忽略清单/处置状态未变 → `plan_from_token` → 规模确认 → 隔离区占用探测（`is_busy`，只读 `probe_busy`：锁文件不存在即判定不忙，存在则尝试独占打开后立即释放，**不建目录、不建锁文件**）→ 原子 `claim(planId)` → 起线程。`claim` 之前的全部步骤都不改变磁盘，也不长期持有 `TrashLock`；真正取锁由 `start_apply` 同步完成。 |
| `plan_from_token` | **重跑唯一 resolver** `plan_group`（受保护路径、隔离区副本、簇完整性），再要求令牌的 `keepPaths` 恰为一簇、`removals` 是其余簇里**若干完整簇**的并集（单文件操作可只移走其中一部分；硬链接不能拆半、不能把整组移走）、`keepPath` 属于保留簇。 |
| 失败语义 | 令牌缺失/过期/被淘汰 → `preview_required`（用户唯一可做的是重新预览）；令牌被改、报告变化、策略变化、忽略清单/处置状态变化、执行层判定变化 → `plan_changed` / `report_changed`。并发双击时第二个请求在 `claim` 处失败，返回 `plan_changed`（计划已被占用），与串行重放（`get` 返回 None）的 `preview_required` 略有不同，前端对两者都提示「重新预览」。**规模超阈值但缺 `confirm`** 也用 `preview_required`：契约没有专门的「需二次确认」码，而该情形下用户必须回到预览弹窗输入 DELETE 再执行，动作与「重新预览」一致；`current` 里带 `confirmRequired: true` 供前端区分文案。 |
| 一次性 | `claim(planId)` 在锁内取出并删除，双击只有一个请求能执行；缺 `confirm`、隔离区忙（`is_busy` 同时探测本进程任务与跨进程锁文件）等校验失败**不**消耗计划。 |
| 业务上限 | `MAX_BATCH_GROUPS = 100`：预览时 `groupIds` 超过即 `batch_limit_exceeded`（契约的 1000 只是防滥用硬上限）；路径总数超过 `MAX_TOKEN_PATHS` 同样在签发前返回 `batch_limit_exceeded`，不能留给 `PlanToken.create` 变成 `plan_changed` 死循环。 |

`current_protection_version()` 已接入 M6：输入是「内置软保护（`%LOCALAPPDATA%`、
`%APPDATA%`）+ 内置扫描跳过（`Temp`）+ 用户 `[protect]` 配置」的有效策略
（`ProtectionPolicy.version()`）。同一份配置摘要稳定（不含时间戳）；用户改配置或
切换 `enabled` 都会让未执行的预览 `plan_changed`。

> **历史**：M6 接入前这里用空 soft/scanSkip/exempt + `BUILTIN_PROTECTION_VERSION`
> 占位，当时签发的旧令牌在升级后因 `policySha256` 变化而 409，属期望行为。
>
> `Temp` 同时是「软保护排除子树」：默认不扫描，强制扫描时可清理，不会被标成
> 「程序数据 · 不会移动」。

### M3/M4 端点（S6 + B3，2026-11-29）

| 端点 | 语义 |
|---|---|
| `GET /api/trash?trash=&reportPath=` | 隔离区中心只读快照：`fileCount`/`bytes`/`reclaimableBytes`/`manifestCount`/`batches`（逻辑批次，快照+journal 合并）/`fingerprint`。非法隔离区返回 `reason=trash_invalid` 而不是 500。 |
| `GET /api/empty/preview?trash=&keepManifests=` | 清空预览：文件数、可释放、逻辑批次、`unregisteredFiles`（未登记文件，默认保留的产品决策留给 UI）、`fingerprint`。纯 GET、零副作用。 |
| `POST /api/empty` | `{trash, confirm, purgeManifests?, fingerprint?}`。带 `fingerprint` 时**锁内**重算 `TrashFingerprint.same_as`，不一致 → `trash_changed`（预览后别的窗口又移入了文件）。 |
| `GET /api/restore/preview` | 除既有字段外新增 `trashFingerprint`/`trashFingerprintError`/`manifestSignature`/`restoreId`/`restoreToken`/`restoreTokenError`/`restoreTokens`。`restoreTokens` 是 `{skip, rename?}`：同一次预览对**可安全还原的组**（`groupIds - unsafeGroupIds`）签发 skip 令牌；该批存在冲突时额外签发 rename 令牌，二者 `groupIds`/`trash`/指纹相同、`digest` 不同，前端切换「保留两者」无需二次预览。`restoreToken` 仍指向主令牌（skip，或纯冲突批次的 rename）；无可签令牌时为 null 并在 `restoreTokenError` 说明。令牌与 `manifestSignature` 只覆盖 safe 组。`truncated` 现在也包含「状态回填被 `MANIFEST_SCAN_LIMIT` 截断」。 |
| `POST /api/restore` | 优先走令牌：`{trash, restoreId?, restoreToken}`；锁内重算隔离区身份与 manifest 签名，任何变化 → `restore_changed`。无令牌的旧请求体仍可用（保留旧状态码），但锁内同样重跑组归属校验。 |
| `POST /api/reveal` | `{reportPath, path}`，只 `explorer /select,<path>`；路径必须属于该报告的结果且 canonical 在扫描根下，不启动文件本身。 |
| `POST /api/report/state` | `{reportPath, groupId, state}`，手动标记：`state` 只接受 `ignored`（忽略此组）与 `pending`（恢复为待处理，写墓碑）。其它值 → `state_invalid`(422)；组不存在 → 404；状态文件写失败 → 500。只改状态文件，不移动文件、不签发令牌。语义见 §13.2。 |
| `GET /api/meta`、`GET /api/config` | 新增 `protection` 摘要（`enabled/soft/scanSkip/exempt/builtinVersion/reference/allowOverride:false`），只读、无放行入口。`reference` 是 `[reference] dirs` 生效的基准目录，与保护分开列出。 |
| `GET /api/browse?path=` | 文件夹选择器：只列子目录、不跟随重解析点、标注 `skipped/skipReason`（与扫描的目录黑名单同源）；省略 `path` 时返回 `volumes`/`places`。拒绝 UNC/相对路径/`..`/扩展前缀 → `config_invalid`。 |

`POST /api/apply/preview` 的响应新增 `groups[]` 逐组明细：
`{groupId, keepPath, keepPaths, removals[{path,size}], filesToMove, freedBytes, freedText, skipped, skippedReason}`；
`skipped` 是稳定码（`already_handled`/`not_confirmed`/`ignored`/`below_min_savings`/
`reference`/`protected`/`in_trash`/`single_cluster`/`invalid_keeper`/`not_actionable`）。
请求新增 `items: [{groupId, keepPath?, removePaths?}]`，优先于 `groupIds`；同一组出现两次
→ `config_invalid`，超过 100 组 → `batch_limit_exceeded`，空数组表示「什么都不清理」
（合法，但不签发令牌）。

`removePaths` 是单文件操作（组内只移走其中一部分副本）：给出时只移走这些
路径所在的**完整物理簇**，其余副本保留。服务端强制校验（`_select_removal_clusters`，
违反即 `config_invalid` 422）：每个路径必须属于该组、不能包含保留项/受保护
副本/隔离区副本、硬链接簇必须整簇给出、至少留下一份。缺省（`null`）表示
整组处置，行为与旧版一致；旧格式令牌（整组 `removals`）因此天然兼容。
令牌绑定的是**实际待移动的路径集合**，预览与执行逐路径一致，`plan_changed`
409 覆盖任何不一致。重建时，令牌的 `removals` 恰为保留簇之外全部簇就按整组
处置重跑（允许含已在隔离区的副本，执行时按「源文件已位于 trash」跳过），
只有真正只移走一部分的令牌才按显式勾选校验。部分处置的组执行后停在
`partial`（组内仍有重复），直到剩余的副本被处置完才升级为 `handled`。

`GET /api/report` 的 `groups[]` 新增 `clusters[]`、`recommendedKeep`、`freedByKeeper`、
`actionable`、`blockReason`、`movableClusters`、`protectedFiles`、`referenceFiles`；
`files[]` 新增 `protection`（`hard`/`soft`/`program_data`/null）、`movable` 与
`reference`（命中基准目录时为目录名，否则 null）。`summary` 新增
`protectedGroups`/`protectedFiles`，顶层新增 `protection` 摘要（其中 `reference`
列出生效的基准目录）。

`clusters` 是**文件对象数组的数组**（前端组卡按簇并排渲染，硬链接整簇合并），
每个文件对象与 `files[]` 同形。簇元信息在平行的 `clusterMeta[]`：
`{key, paths[], occupancy, protected, inTrash, movable, canKeep, reference, freedIfKept}`。
`movable`（能不能被移走）与 `canKeep`（能不能被选作保留项）是两件事：
受保护簇不可移走、但必须保留；组内存在受保护簇时，普通簇可移走却不能选作
keeper（resolver 会整组拒绝）。`freedByKeeper` 只对 `canKeep` 的簇给出数字，
`recommendedKeep` 是 `freedByKeeper` 的键之一；受保护簇存在时它就是受保护簇，
与 `apply.plan_group` 的强制保留一致。

**基准目录（reference）**：`[reference] dirs` 配置的目录子树。它不是保护，
只决定组内保留谁，因此：

- 不进 `ProtectionVersion.policySha256`（改基准目录不会让已签发的预览失效）；
- 基准簇 `movable=false`、`canKeep=true`，是唯一可作 keeper 的簇；
  `plan_group` 强制保留它、拒绝把基准目录里的文件放进 removals，
  `_Executor._precheck` 在移动前再兜底一次；
- 组内 ≥2 个基准簇、或同时存在不同簇的受保护路径与基准副本 → 整组跳过，
  预览 `skipped=reference`（原因文案里含「基准目录」时优先映射为 `reference`）。

> **`invalid_keeper` 已启用（M4）**：`items[].keepPath` 不在该组任何物理簇里
> （含受保护/隔离区副本）时，该组在预览里以 `skipped=invalid_keeper` 出现，
> 不进入计划；不会因为一组选错就整批 422。执行端按令牌重跑 resolver，
> 判定变化仍是 `plan_changed`。

### M2 只读端点（M2-4）

- `GET /api/tasks?limit=1..100` → `{scan:[...], disposal:[...]}`，按 `startedAt`
  倒序，只给摘要字段（含 `startedAt/finishedAt` ISO 与 `durationMs`）；逐组
  id 数组请按任务 id 查 `/api/disposal/{id}`。
- `GET /api/reports?limit=1..200` → `{reportDir, exists, readable, reason, limit,
  total, truncated, reports:[{path,name,size,mtimeNs,modifiedAt,root,startedAt,
  durationMs,partial,filesScanned,groups,confirmedGroups,savingsBytes,freshness,
  canClean,metadata,disposal}]}`。只读 `reportDir` 直接子文件、不递归、不跟随
  重解析点、排除 `*.state.json`；`mtimeNs` 为十进制字符串；`reason` 区分
  `not_found` / `not_a_directory` / `permission_denied` / `io_error`，与
  `exists`/`readable` 组合表达。两者均为纯 GET，无副作用。
- 历史元数据只读每份报告的**文件前缀**（`scan` 位于顶层对象最前面，上限
  256 KiB），不解析整份报告：`root/startedAt/durationMs/partial/filesScanned`
  直接来自 `scan`；`groups/confirmedGroups/savingsBytes` 来自可选的
  `scan.summary`（报告 v1 新增的可选字段，旧报告没有时一律为 `null`，**绝不**
  为了凑数字去整份解析）。
- `freshness` 直接取 `report_freshness(scan.startedAt)`（`fresh` / `expired` /
  `age_unknown`）；`canClean = freshness == "fresh" and partial is False`，与
  `/api/report` 的 `snapshot.capabilities.canApply` 同构。前端只负责展示，
  不自行按 24h 推算「可用」。
- `metadata` 表达前缀读取结果：`ok` / `truncated`（前缀读完仍未读到 `scan`，
  报告未必非法）/ `invalid`（前缀不是合法 JSON 对象）/ `unreadable`（读盘
  失败）。非 `ok` 时元数据视为未知，`freshness=age_unknown`、`canClean=false`。
- `disposal` 只读 `<report>.state.json`（上限 4 MiB），给出
  `{handled,partial,ignored,pending}` 组数；没有状态文件、身份不匹配或版本
  不符时为 `null`（「无处置记录」，不冒充「全部待处理」）。**不扫隔离区
  manifest**：列表是首屏功能，逐份枚举 manifest 会把一次列表变成 N 次目录
  扫描。因此这些数字是「状态文件里记着的」，可能少于实际处置。
- `DELETE /api/reports?path=...` → `{deleted, path, stateRemoved, reportDir}`。
  安全边界（不满足一律拒绝，不做「顺手修正」）：
  - 必须是 `.json`，且不是内部 `.state.json`，否则 `report_invalid`(422)；
  - 文件不存在 → `report_missing`(404)；
  - 路径本身是重解析点（符号链接 / junction）→ `report_invalid`；
  - 规约后（`safety.canonical`）的**父目录**必须等于规约后的 `reportDir`，
    挡住 `..`、跨盘与 junction 逃逸；
  - 只删除报告文件与它自己的 `.state.json`，**不触碰隔离区**：已移入隔离区
    的文件仍可还原，磁盘上的重复文件也不会被改动。

> **错误码归属（§10 的 `invalid_keeper`）**：本批执行层统一返回 `plan_changed`
> —— 令牌自洽但 keeper/簇与 resolver 重算结果不符时，用户能做的只有重新预览，
> 与 `plan_changed` 的语义完全一致；`invalid_keeper` 预留给 M4 逐组改选 keeper
> 的入口（届时「改选后不合法」是参数错误，与「计划过期」不同）。
>
> **M4 已启用 `invalid_keeper`**：逐组改选时 `items[].keepPath` 不在该组物理簇
> 里（含选到受保护/隔离区副本），预览把该组标成 `skipped=invalid_keeper` 并
> 从计划里剔除，其余组照常执行。执行端仍按令牌重跑 resolver：预览与执行之间
> 判定变化一律 `plan_changed`。
>
> **keep 策略枚举非法**（如 `"oldest"`）报 `config_invalid`(422)，不是
> `invalid_keeper`：后者在 §10 专指「用户选的 keeper 受保护/在隔离区/已变化」，
> 用在这里会让 M4 无码可用，前端动作也会错（改策略 vs 改选保留项）。

> **请求体/查询参数形状非法**（Pydantic 校验失败，如 `planToken` 传字符串、
> `limit=0`）统一转成 `config_invalid`(422) 契约错误体，不再漏出 FastAPI 默认的
> `{"detail":[{loc,msg,type}]}` 数组 —— 前端 `api()` 只认 `detail.message`。

> **隔离区不可用 ≠ 占用**：`is_busy` 只把「锁文件被另一句柄独占」
> （`ERROR_SHARING_VIOLATION`/`ERROR_LOCK_VIOLATION`）判为 `trash_busy`；无权限、
> 盘符无效、父目录建不了等报 `trash_invalid`，否则用户会永远重试一个不可能成功的
> 隔离区。`is_busy` 用只读 `probe_busy`，不建目录、不建锁文件。

> **计划回存不续期**：`claim` 之后起线程失败（并发抢锁、线程创建失败）会把计划
> 放回存储，但保留原 `expires_at` —— 回存不能把快过期的计划续成「再 30 分钟」。

> 第 1 批只交付端点，第 2 批（信任 UI）接前端消费；**两批均已完成**：`main.js`
> 调用 `initTasks`/`initReports` 与 `refreshTasks`/`refreshReports`，`tasks.js` 请求
> `/api/tasks`、`reports.js` 请求 `/api/reports`。`/api/meta.lastReport` 现在只用于
> 刷新页面后恢复「当前结果」身份条。

#### 13.2 手动状态与「恢复为待处理」墓碑（v0.2 P2，2026-12-01）

背景（GAP-ANALYSIS §5 P2）：`sync_after_restore` 失败时（还原已经落盘、
manifest 已是 `restored`，但状态回填失败），结果页会把组继续显示成
`handled`/`partial`，而这两个状态此前只提供「还原此组」。用户唯一的纠偏手段
是 CLI 或手改 `<report>.state.json`。本批为它们补「恢复为待处理」入口，并把
它与 pending 墓碑的交互固定下来。

**状态与来源。** 每组的状态只有四个取值：`handled` / `partial`（处置结果，
状态文件优先、manifest 兜底）、`ignored`（用户显式忽略，只存在于状态文件）、
`pending`（没有记录，或用户显式恢复后写入的墓碑）。视图里墓碑与「从未处理
过」完全一致（`report_view.build_view` 把 pending 记录的 `disposal` 置 null，
并重新计入可节省空间）。

**允许的转换。** 端点只接受两个目标值，其余一律 `state_invalid`。它**不**
按当前状态设白名单（既有语义：撤销忽略、忽略任意组一直是允许的），只约束
「能写成什么」：

| 当前状态 | 目标 `ignored` | 目标 `pending` |
|---|---|---|
| `pending`（无记录） | 允许（忽略此组） | 允许，幂等（写墓碑，仍是 pending） |
| `ignored` | 允许，幂等 | 允许（撤销忽略，既有功能） |
| `handled` / `partial` | 允许（既有行为；前端只在 `partial` 组显示「忽略此组」） | 允许（本批新增：状态失同步的手工兜底） |
| 直接写 `handled`/`partial` | — | — → `state_invalid` |

不允许从手动入口把组直接标成 `handled`/`partial`：这两个状态只能由处置结果
或 manifest 产生，否则用户可以让一组「看起来已处置」而文件其实从未移动，
状态文件也就失去了「磁盘上发生了什么」的可信度。转换由
`report_state.set_manual_group_state` 落盘，服务端不另行维护第二份状态机。

**墓碑为什么能生效。** `load_effective_state` 先取状态文件记录，再用
`groups.setdefault(group_id, record)` 合并 manifest 回填；`pending` 记录是
真实存在的键，因此 `setdefault` 不会覆盖它，manifest 里的同组 `completed`
动作被压制。`sync_after_restore` 也显式跳过 `ignored`/`pending` 记录。若状态
文件被外部删除、损坏或版本不符，记录整体丢失，回填会重新把该组标成
`handled`——这是既有语义，本批不改变；文档在此写明，避免用户以为墓碑永久。

**不会重复处置同一文件。** 恢复为待处理后组重新可勾选，但再次处置仍要
走 preview → planToken → 24h/指纹/保护版本/忽略清单校验。报告记录的是
文件**原路径**，因此 `plan_group` 的隔离区判定（`skipped=in_trash`）只在
「报告本身扫描的就是隔离区」时才命中；常规情况下预览照常列出这些文件，
但 `missingFiles` 已如实指出它们不在磁盘上（前端提示「会被跳过」），执行期
`_validate_live_file` 把它们计为缺失、一个都不移动。此时
`moved == 0` 且 `blocked == 0`，按 `_Executor.move_clusters` 的既有口径
（`missing > 0 and blocked == 0`）该组会被重新标回 `handled` —— 墓碑被覆盖，
状态回到与磁盘一致。这不是缺陷：恢复为待处理适用于「文件确实已回到原处、
只是状态没回填」的场景；文件仍在隔离区时点它，再处置一次只会把状态改回
已处置，不会移动或删除任何东西。文件已被还原回原处时，它们作为活文件正常
通过预检（`_validate_live_file` 校验大小与 mtime，`shutil.move` 还原保留
mtime），可以真正再次处置。

**副作用：pending 组不能从结果页还原。** 结果页的还原入口（
`restore_target_groups` / `build_restore_preview`）只把 `handled`/`partial`
视为可还原。因此对「文件仍在隔离区」的组点「恢复为待处理」后，结果页不再
提供「还原此组」；需要还原时应先还原、再恢复，或用 CLI。前端确认弹窗必须
如实说明这一点，不能承诺「恢复后仍可还原」。

**不绕过时效与令牌。** 该端点只写 `<report>.state.json`：不移动文件、不签发
`PlanToken`/`RestoreToken`、不检查 24h 时效。它改变的只是「哪些组算已处置」，
后续真正的处置/还原仍分别受 §9 时效与 §5/§6 令牌约束。

**与冻结契约的关系。** 没有新增或修改任何契约对象（`ReportFingerprint` /
`TrashFingerprint` / `PlanToken` / `RestoreToken` / `ProtectionVersion`）、
`CONTRACT_VERSION` 不变、既有 17 个错误码的值与 HTTP 映射不变；只按 §12.4
追加了 `state_invalid`。状态文件是 v1 的私有持久化格式，不在契约对象之列。

### 所有线共同

- `CONTRACT_VERSION`、`MAX_TOKEN_GROUPS`、`MAX_TOKEN_PATHS`
- `ContractError` 的 `code/http_status/detail/body`

---

## 14. 与计划文档的冲突与保守取舍

| # | 冲突/歧义 | 取舍 | 理由 |
|---|---|---|---|
| 1 | PLAN-V0.2 §M2 写「指纹用 `mtime_ns` 整数」 | JSON 一律十进制字符串 | IMPLEMENTATION-PLAN §1.2 与第 0 批任务明确要求；JS Number 53 位会丢纳秒 |
| 2 | 字段名 `mtime_ns`（PLAN） vs `mtimeNs`（IMPLEMENTATION-PLAN） | `mtimeNs` | 以逐文件实施计划为准，且与现有 Web 驼峰风格一致 |
| 3 | `RestoreToken.report` 是否可为 null（IMPLEMENTATION-PLAN §5 待拍板的「报告丢失时按批次还原」） | 必填，不允许 null | 该产品决策尚未确认；宁可让安装包用户走 CLI/导出清单，也不先开放无报告还原 |
| 4 | 「超过 24 小时」的字面含义 | 恰好 86400 秒即过期 | 有效窗口取半开区间，更保守；多拒一次比拿 24h 前的报告误删好 |
| 5 | `TrashFingerprint.keepManifests` 是 bool 还是计数 | bool | 与 `EmptyOptions.keep_manifests` 同名同义；计数已有 `manifestCount` |
| 6 | `PlanToken.groups[].skipped` 的形状 | 组级可空原因字符串 | 计划只给出单字段；逐文件跳过明细属于易变预览数据，执行前必须重新校验，不应固化进令牌 |
| 7 | `latestManifestMtimeNs` 未标 `?` | 允许 null，但仅当 `manifestCount==0` | 空隔离区也必须能生成指纹；有 manifest 时必须给出时间 |
| 8 | `manifestCount` 是否含 journal | 按逻辑批次计数：快照 + journal 合并为一批，journal-only 也算一批 | journal 是崩溃恢复的权威动作来源；只看快照会漏掉「刚移动、未落快照」的文件 |
| 9 | 错误码列表以 `...` 结尾 | 追加 `trash_busy`、`trash_invalid` | 现有 `TrashBusy`/`TrashError` 需要稳定机器码；值一旦发布不再改 |
| 10 | `scanStartedAt` 标为必填但允许缺失的场景 | 键必须存在，值可为 null/空串/≤1024 字符的非法值 | 既保持字段表严格，又满足「查看可用、清理 fail-closed」；超长值视为报告格式错误 |
| 11 | `truncated` 不参与摘要 | 不参与 payload/manifest 摘要；任一侧为 true 时 `same_as=false`；令牌 digest 覆盖该字段（合法令牌只允许 false） | 摘要用于比较同一批已枚举内容；安全标志必须绑定到令牌，否则截断状态可被忽略 |
| 12 | `TrashFingerprint.bytes` 的口径 | 物理占用（allocated） | 与清空后的「实际释放」同口径，避免硬链接虚报 |
| 13 | PLAN 要求「对完整枚举计算」 | 契约不检查完整性，只提供 `truncated` 标志 | 枚举属于 M3 业务；M3 必须在 `truncated=true` 时拒绝签发令牌/清空 |
| 14 | 报告 `sha256` 的 64 MiB 阈值 | 只给常量，不在契约强制 | 「默认只对 ≤64MiB 计算」是 M2 策略，强制会把大报告的额外校验变成非法 |
| 15 | `PlanToken.policy` 的取值集合 | 只约束为小写标识符，不枚举 | 避免 v0.3 新增 `oldest/largest` 等启发式时被迫改契约；当前推荐值写进文档 |
| 16 | `report_path_key` 与 `safety.canonical` 的分工 | 报告/令牌/策略用 normcase(abspath)；隔离区物理身份与执行层安全判定用 canonical | 令牌解析不能依赖 live 文件系统（junction 变化会让未篡改令牌失效）；隔离区必须解析 junction/短名 |
| 17 | `markerSha256` 是否允许 null（旧隔离区没有 marker） | 必填；无 marker 的旧隔离区先在 CLI 显式 `--adopt`，Web 不替未标记目录「祝福」 | 给已有目录补 marker 等于把它认定为可被 `empty` 清空的隔离区；这正是假 manifest 漏洞的核心，不能由 Web 自动完成 |
| 18 | 契约对象是否容忍未知字段 | 五类对象全部拒绝；只有报告文档（`load_report`）与 coverage 内容容忍 | 指纹会嵌进令牌参与授权，忽略未知字段等于按不完整语义执行；报告文档是长期用户数据，必须前向可读 |
| 19 | 非纳秒整数是否允许超过 2^53 | 限制在 `0..2^53-1`；纳秒走字符串 int64 | 这些值会以 JSON 数字进入浏览器，超过 2^53 会丢精度；mtimeNs 已用字符串规避 |
| 20 | manifest 排序键：计划写 `name+size+mtimeNs` | 用 `normcase(abspath(path))+size+mtimeNs` | 不同子目录可能有同名 manifest；用绝对路径键才不会混淆。M3 必须以 §4.3 为准 |
| 21 | `PlanToken.policy` 的推荐值只描述 keeper 策略 | 完整执行选项由服务端 `PreparedPlan` 绑定；gate 必须以 PreparedPlan 句柄（或完整策略派生的唯一 `policy` 标识）定位计划，禁止仅凭 digest 认定同一计划 | 两个预览的令牌字段相同但 trash/minSavings/verifyContent 不同时，digest 可以相同；安全依赖 PreparedPlan，不依赖 digest 单独定位 |
| 22 | 单卷约束（隔离区与扫描同盘）是否写进契约 | 不写进契约对象；由 M2/M3 在执行层校验（`drive_of(report.root) == drive_of(trash)`），跨盘返回 `trash_invalid`/`report_invalid` | 契约只校验路径语法；同盘是业务不变量，涉及 `report.root`（报告内容）而不是指纹字段，放在执行层才能看到真实盘符 |

---

## 15. 不变量速查（评审用）

1. 任何 `mtimeNs` 出现在 JSON 里都是字符串；任何 JSON 数字都会被拒绝。
2. 令牌 digest 覆盖嵌套对象；改任何字段都必须 `*_changed`。
3. `PlanToken.items` 与 `groups` 的 groupId 一一对应、同序；keeper 必须在
   `keepPaths` 内；同一路径不得出现在两个组或两个角色中。
4. `RestoreToken.effectiveGroupIds` 非空、升序、唯一；执行时不得重新推导。
5. `TrashFingerprint.truncated=true` → 不签发还原令牌、不允许清空。
6. marker 缺失/不可读 → 不生成 `TrashFingerprint`（M3 返回 `trash_invalid`）。
7. 恰好 86400 秒 → `expired`；未来/缺失/非法 `startedAt` → `age_unknown`。
8. 错误码字符串、HTTP 映射、摘要算法在 v1 内不再变化。
9. 报告 v1 只加可选字段（`load_report` 容忍未知字段）；五类契约对象一律拒绝未知字段。
10. `REPORT_MAX_AGE_SECONDS` 的唯一来源是 `dupfind/contracts.py`。`config.py` 后来
    增加了 M6 保护配置字段（`protect_soft`/`protect_scan_skip`/`protect_exempt`/
    `protect_enabled`/`protect_builtin_version`），但未复制这个常量。
11. `previewedAt` / `issuedAt` 由 `create` 折算 UTC 秒级；同一时刻的
    `datetime`、`isoformat()`、`+08:00`、`Z` 摘要一致。
12. `payload` 的 `relpath` 精确去重，不做 Unicode casefold；令牌/策略路径键
    不 realpath，隔离区物理身份才用 `canonical`。
13. `POST /api/report/state` 只接受 `ignored`/`pending`；`handled`/`partial`
    只能由处置结果或 manifest 产生，手动入口写它们 → `state_invalid`。
14. `pending` 记录是墓碑：压制 manifest 回填；状态文件丢失时回填会重新标回
    `handled`。墓碑组不能从结果页还原（还原入口只认 `handled`/`partial`）。
