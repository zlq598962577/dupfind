# 报告加载性能优化设计（v0.2）

> 状态：**方案 A 已实施，但性能验收未达标**（2026-11-30）——38.9MB 报告 `build_view` 实测 19.6s，目标 < 10s，约为目标的 2 倍；B、C 均未实施。
> 关联问题：扫描 E 盘生成报告后重新打开程序，点击「最近结果」约 6 分钟才显示。
>
> **结论：v0.2 的大报告加载性能未达到设计目标。** 方案 A 把 22.9MB 报告的 `build_view` 从 133.4s 降到约 11s，把 38.9MB 报告从预计 4–5 分钟降到 19.6s；改善显著，但两份报告都仍超出 < 10s 目标。「大报告加载较慢」作为已知限制保留，需要方案 B（服务端分页/筛选）才能补齐。

---

## 1. 实测数据

用仓库内 E 盘历史报告做分阶段计时（只读，未改代码）：

| 阶段 | `scan-20261125`（22.9MB） | `scan-20261106`（38.9MB） |
|---|---|---|
| 报告规模 | 21541 组 / 51628 文件 / 6105 目录 | 40564 组 / 89724 文件 / 6107 目录 |
| `load_report` 解析 | 0.73s | 2.10s |
| `load_effective_state`（状态 + manifest） | 0.01s | 未测（同量级） |
| **`build_view` 构建视图** | **133.4s** | 预计 4–5 分钟（估算，未实测） |
| 视图 JSON 序列化 | 1.3s / **67.3MB** | 预计 ~130MB（实施前估算，未实测） |

前端首屏只渲染 20 组（`PAGE_SIZE = 20`），**渲染不是瓶颈**；瓶颈全部在后端视图构建与超大 payload。

`build_view` 的 cProfile 热点（21541 组）：

```
build_view                       133.4s
├─ _group_payload                132.3s
│  ├─ clusters_with_meta          93.7s
│  │  ├─ _is_in_trash             50.8s   (95,961 次)
│  │  └─ protected_reason         35.9s
│  └─ protection_by_path          25.6s   ← 与上面重复判定同一批文件
└─ nt._getfinalpathname            40s    (219,440 次 realpath)
```

## 2. 根因

三个问题叠加，且都属于「打开报告时对全部文件做安全判定」这一件事：

1. **同一判定重复 2–3 次**：`_group_payload` 逐文件算 `protection_category`；
   `clusters_with_meta` 逐簇逐文件再算 `protected_reason`；`plan_group` 内部
   又对每个待删文件再算一遍。
2. **目录级结果未复用**：保护判定（是否在保护子树）与隔离区判定（是否在
   trash 下）对同一目录下的所有文件结果相同，但实现按文件调用
   `CanonicalCache.canonical()` —— 84 万次调用、22 万次
   `nt._getfinalpathname`（每次约 0.18ms，在 E 盘机械盘上更慢）。
3. **一次性返回全部组详情**：67MB（38.9MB 报告估算约 130MB，实测 116MB，见 §3.4）的 JSON，`clusters`
   里又重复内嵌了 `files` 的全部文件对象，体积翻倍；前端只用得到首屏 20 组。

## 3. 方案 A：目录级判定缓存 + 判定去重（纯后端）

### 3.1 目标与约束

- 目标：`build_view` 降到 **< 10s**——22.9MB 报告从 133.4s 起，38.9MB 报告从预计 4–5 分钟起；且**不改变任何判定语义**。
- 约束：
  - 视图与预览/执行必须同源：视图标"不可移动"的，执行也必须拒绝；反之亦然。
  - 不改前端契约（`/api/report` 响应形状保持不变）。
  - 执行端 `apply/restore` 的行为与性能不受影响（可选参数默认 `None`）。

### 3.2 设计：`PathJudgement`（一次视图一个实例）

新增 `dupfind/judgement.py`（设计时曾考虑放在 `report_view.py` 内部或 `web/` 下，最终落在核心层，见 §3.4 差异说明）：

```python
class PathJudgement:
    """一次视图构建内的保护/隔离区判定缓存。

    对普通文件，判定结果只取决于所在目录：
    - 保护：子树前缀比较只用到 canonical 后的父目录部分；
    - 隔离区：commonpath 比较同理。
    同一目录只判定一次（对合成探针路径），特殊文件名回退逐文件。
    """

    def __init__(self, policy, trash, cache: CanonicalCache):
        ...

    def protection_category(self, path) -> str | None: ...
    def protected_reason(self, path) -> str | None: ...
    def in_trash(self, path) -> bool: ...
```

**目录级判定实现（探针法）**：

- 对文件 `path` 取 `parent = ntpath.dirname(path)`；
- 若路径"普通"（父目录非盘符根、文件名不含 `~`、无尾随空格/点），用探针路径
  `canonical_directory(parent) + "\\__dupfind_view_probe__"` 调用现有
  `protection_category()` / `_is_in_trash()`，结果按目录键缓存；
- 探针路径的 `canonical` 会命中 `CanonicalCache` 的父目录缓存，成本接近纯内存；
- 特殊路径（根目录文件、8.3 短名、尾随空格/点）**回退逐文件**调用原函数——
  这些恰恰是 `CanonicalCache` 明确不做目录缓存的情况。

**语义等价论证**（测试要逐条覆盖）：

| 判定 | 目录级为何等价 | 例外（已实现回退） |
|---|---|---|
| 硬保护 `safety.protected_reason` | 系统目录子树判定只看父目录 | 盘符根下的系统文件（`pagefile.sys` 等）按文件名；父目录经 junction 解析到盘符根；均回退逐文件 |
| 软保护 `_subtree_reason` | `key.startswith(root_key + "\\")`，`key` 的前缀即已规约父目录 | 根目录/特殊文件名回退；文件路径恰等于某个规则根时也回退（相等分支） |
| 程序数据 `_program_data_name_reason` | 目录段相同；名字判定已改为按 `/` 与 `\` 两种分隔符分段 | **文件名本身**是 `AppData`/`ProgramData`/`Program Files` 时回退逐文件 |
| 隔离区 `_is_in_trash` | `commonpath([path_key, trash_key])`，结果由父目录决定 | 无（根目录文件回退） |

缓存键与探针的约束（实现时必须保持）：

* 目录键只折叠大小写、**不做 normpath**：`D:/a`、`D:\a`、`C:\x\..\a` 是同一
  物理目录，但名字判定按原始分段进行，归并键会让先被查询的写法替整个目录
  定结果；保留拼写则各自与逐文件判定一致。
* 探针文件名包含 Windows 文件名非法字符（`<dupfind-judgement-probe>`），
  不可能与真实的隔离区目录或保护根同名。
* 执行端 `web/plan.py:plan_from_token` 与 CLI 交互模式同样使用
  `PathJudgement`，保证预览、令牌重建与交互重算的 keeper/removals 同源；
  `_Executor._precheck` 仍逐文件复核，作为最后防线。

### 3.3 代码改动清单

| 文件 | 改动 |
|---|---|
| `dupfind/judgement.py`（新增） | `PathJudgement` 缓存层（设计稿原写作 `ViewJudgement`），目录键 = `normcase(dirname)`；另有文件级 memo，上限 20 万条 |
| `dupfind/report_filter.py` | `clusters_with_meta(..., judgement=None)`：`reasons` 与 `_cluster_in_trash` 改走 judgement；不传时行为不变 |
| `dupfind/apply.py` | `plan_group(..., judgement=None)`：`_is_protected_cluster` / `_trash_cluster` / `_resolve_explicit_keeper` 支持 judgement；执行端不传，行为不变 |
| `dupfind/web/report_view.py` | `build_view` 创建 `PathJudgement`；`_group_payload` 的 `protection_by_path` 与 `clusters_with_meta` 共用；删除重复判定 |
| `dupfind/web/server.py` | 预览路径（`/api/apply/preview`）同样传入 judgement，保证视图与预览一致 |

**去重要点**：`_group_payload` 里现在先算 `protection_by_path`（逐文件），
`clusters_with_meta` 里再算一遍 `protected_reason`，`plan_group` 里第三次算。
改为：

- `judgement.protection_category(path)` 每文件最多一次（内部目录级缓存，几乎 O(1)）；
- `clusters_with_meta` 的 `reasons` 直接用 `judgement.protected_reason(path)`（与
  `protection_category` 可共享同一底层结果，避免两套判定口径）；
- `plan_group` 传入 judgement 后不再触碰 `protection`/`safety` 的本体函数。

### 3.4 收益估算与实测

**估算**（实施前基于 22.9MB 报告数据预测，已被实测推翻，见下）：

| 指标 | 现在（22.9MB） | 方案 A 后（估算） |
|---|---|---|
| `canonical()` 调用 | ~84 万次 | ~1.2 万次（6105 目录 × 2 类判定 + 特殊文件） |
| `_canonical_full` → `nt._getfinalpathname`（realpath 实际调用） | 219,440 次 / 40s | ~1.2 万次 / ~2s（**估算偏高**，实测见下表） |
| `build_view` | 133.4s | **3–8s**（**估算偏低**：22.9MB 实测约 11s，38.9MB 实测 19.6s） |
| 判定语义 | — | 完全不变（有等价性测试兜底） |

> 估算依据：本机 SSD 上 realpath 40s；E 盘上 realpath 更慢，但调用次数下降
> 两个数量级，同比缩减。其余 Python 开销（dict/路径拼接）随缓存命中一并消失。

**实施后实测**（同一批报告，只读；本节数字为全文权威口径）：

| 指标 | 实施前 | 实施后 |
|---|---|---|
| 22.9MB 报告 `build_view` | 133.4s | **约 11s**（多次 10.9–12.2s） |
| 38.9MB 报告 `build_view` | 预计 4–5 分钟 | **19.6s** |
| `_canonical_full` 调用（22.9MB） | 219,440 次 | **88–296 次**（比估算的 ~1.2 万次更低：文件级 memo 又把重复判定合并了一层） |
| 端到端 `GET /api/report`（38.9MB） | 分钟级 | **19.2s / 116MB payload**（另一次测量，见下） |

> **验收结论：未达标。** 38.9MB 报告 `build_view` 实测 19.6s，目标是 < 10s，
> 约为目标的 **2 倍**（超出 9.6s）；22.9MB 报告约 11s 同样未达 < 10s。
> 估算的 3–8s 明显偏乐观：调用次数确实降了两个数量级（见第三行），但
> 剩余时间主要花在为全部 4 万组构建完整 payload 上，与 canonical 次数无关。
> 端到端 19.2s 与 `build_view` 的 19.6s 是两轮独立测量，未记录同轮对照，
> 因此不能据此判断端到端更快（端到端理应 ≥ `build_view`）；比较
> `build_view` 时以 19.6s 为准。

实施与设计稿的差异：

* `PathJudgement` 落在核心层 `dupfind/judgement.py` 而不是 `web/`：
  `build_plan`（CLI 与预览共用）也要用，放在 web 会形成反向依赖。
* 判定合并为文件级 memo：同一文件在 `_group_payload`、`clusters_with_meta`、
  `plan_group` 里会被问 3 次以上，目录级缓存之上再加一层 path → (类别, 原因,
  是否为隔离区) 的缓存。
* `plan_group` 新增可选 `clusters` 参数：`clusters_with_meta` 已聚好簇，
  不再让 `plan_group` 重复聚一次。
* 审查发现并修复了三类「探针不等价」：文件名本身是程序数据目录名、父目录
  经 junction 解析到盘符根、探针名与真实目录同名；目录缓存键不再做
  normpath，避免不同拼写互相污染。`web/plan.py` 与 CLI 交互模式也改用
  `PathJudgement`，消除预览与执行端的判定源分裂。
* 文件级 memo 设 20 万条上限，超过后仍走目录缓存。
* 剩余约 11s（22.9MB）/ 19.6s（38.9MB）是「为全部组构建完整 payload」的固有
  成本（对象构建 + 67–116MB JSON）——这正是方案 A 未能达到 < 10s 目标的
  部分。这部分属于方案 B 的范围：分页后只为当前页构建详情，首屏
  可降到 1 秒级。

### 3.5 测试

- **等价性测试**（新增 `tests/test_view_judgement.py`，7 条）：
  - 随机/参数化目录与文件名（普通、`~`、尾随空格、盘符根、junction），
    逐条对比 `PathJudgement` 与逐文件原函数结果；
  - 用 `monkeypatch` 包住 `PathJudgement._compute` 计数：合成报告
    （100 目录 / 1000 文件 / 500 组）断言 `_compute` 调用次数 ≤ 目录数 + 50，
    且严格少于文件数。
- **回归**：`test_web_plan.py`、`test_m6_protection.py`、`test_web_state.py`、
  `test_contracts.py`、`test_m4_consistency.py` 在实现提交 `1c8b912` 上全绿
  （该提交记录全量 912 条通过；本次文档修订未重跑）。
- **端到端**：已在同一份 E 盘报告上复测 `build_view`：38.9MB 实测 19.6s、
  22.9MB 约 11s，**均未达 < 10s 目标**（见 §3.4 验收结论）。

## 4. 方案 B：摘要 + 分页（前后端契约调整）

方案 A 后，22.9MB 报告的 `build_view` 从 133.4s 降到约 11s，38.9MB 报告从
预计 4–5 分钟降到 19.6s；改善明显但**仍未达 < 10s 目标**；同时 67–116MB 的
payload 仍会让浏览器解析卡顿、内存占用数百 MB。方案 B 让首屏只拿摘要与
第一页组，既补齐 A 未达成的性能目标，也解决 payload 问题。

### 4.1 API

保持 `GET /api/report` 现有语义（默认全量，兼容旧前端与测试），新增可选参数：

```
GET /api/report?path=...&groupsLimit=50&groupsOffset=0
    &status=confirmed&category=user&disposal=pending
    &minSavings=0&search=报告&sort=savings
```

- `groupsLimit=0`（默认）→ 全量，行为不变；
- `groupsLimit>0` → 响应中 `groups` 只含该页，新增 `groupTotal`、`groupsOffset`；
- 筛选/排序在**服务端**执行，字段与前端现有筛选一致；
- 全选当前筛选结果：

```
GET /api/report/groups/ids?path=...&status=...&category=...&disposal=...
    → { "ids": [1, 5, 9], "total": 3 }
```

只返回满足条件且**可处置**（confirmed、物理簇 ≥2、无保护阻塞、未处置/忽略）的组 id。

预览/执行接口不变（仍按 groupIds / 计划令牌）。

### 4.2 前端改动

| 模块 | 改动 |
|---|---|
| `reports.js` | `loadReport` 请求摘要 + 首页；`state.view.groups` 只保存当前页 |
| `results.js` | `filteredGroups`/`sortGroups` 改为服务端参数；「加载更多」改为请求下一页并 append；搜索、排序变化时防抖重新请求 |
| `state.js` | 新增 `groupTotal`、`pageOffset`；`selectedMeta`（勾选时记录的轻量元信息：savingsBytes、physicalCount、status、category、disposalState）用于操作栏与 `isDisposable` 判定 |
| `disposal.js` | 预览/处置不变（按 id）；操作栏统计改用 `selectedMeta` |
| `trash.js` | 不涉及 |

### 4.3 边界与兼容

- 组数 ≤ 2000 的报告仍可一次全量返回（`groupsLimit=0`），避免小报告多一次请求；
- 处置完成后的 `reloadReport` 重新拉摘要 + 当前页，滚动位置回到顶部（可接受）；
- 筛选后已选但不可见的组：保持现有 `pruneSelection` 语义（只保留当前筛选内可处置的组），服务端 ids 接口用于「全选」。

## 5. 方案 C：视图/摘要磁盘缓存（可选，兜底）

- 键：报告指纹（path + size + mtimeNs + sha256）+ ignore 文件内容哈希 +
  state 文件 mtime + protection policy 版本；
- 值：`build_view` 结果（pickle/JSON），存 `%LOCALAPPDATA%\dupfind\cache\`；
- 命中后二次打开 < 1s；失效条件必须覆盖 ignore/state/policy 变化；
- A+B 落地后收益主要在"反复打开同一份大报告"，优先级最低。

## 6. 当前状态小结与实施顺序

### 6.1 当前状态（v0.2）

| 方案 | 状态 | 结论 |
|---|---|---|
| **A：目录级判定缓存 + 判定去重** | **已实现，验收未达标** | 38.9MB 报告 `build_view` 实测 19.6s，目标 < 10s，**约为目标 2 倍**（22.9MB 报告从 133.4s 降到约 11s，同样未达）；两份报告都已大幅改善。实现提交 `1c8b912` 记录全量 912 条测试通过（本次文档修订未重跑）；浏览器回归未单独记录。 |
| **B：摘要 + 服务端分页/筛选** | **未实施**（预计 2–4 天） | 是补齐 < 10s 目标与首屏 payload 的必经之路。需先用真实大报告数据确认收益再开工；**最大成本陷阱是服务端分页/筛选**（`groupsLimit`/`groupsOffset`/`groupTotal` + 全选 ids 接口 + 前端选择状态重构），不是后端构建本身。 |
| **C：视图/摘要磁盘缓存** | **未实施**（可选，优先级最低） | 只优化「反复打开同一份大报告」，A+B 落地后再考虑。 |

**结论：v0.2 的大报告加载性能未达到设计目标（`build_view` < 10s），「大报告加载较慢」作为已知限制保留**，待方案 B 解决。

### 6.2 实施顺序与验收标准

1. **A（1–2 天，代码已完成，性能验收未达标）**：实现 `PathJudgement` + 三处调用点 + 等价性/计数测试；
   验收：E 盘 38.9MB 报告 `build_view` < 10s —— **实测 19.6s，约为目标的 2 倍，未达标**（见 §3.4）；
   在实现提交 `1c8b912` 上全量 912 条测试通过（本次文档修订未重跑；2026-12-01 合入四个功能分支后当前基线为 1029 条收集 / 1028 passed + 1 skipped）；
   浏览器功能回归未在本轮单独记录（见 `docs/manual-matrix.md`）。
2. **B（2–4 天，未实施）**：API 分页/筛选 + 前端分页与选择状态重构；
   验收：首屏 payload < 2MB、打开到可交互 < 5s；筛选、全选、预览、处置、
   刷新状态、目录面板数字全部正确；旧报告（无 coverage 等字段）不受影响。
3. **C（可选，未实施）**：二次打开 < 1s。

## 7. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 目录级判定与逐文件判定不一致（安全语义） | 等价性测试 + 探针法只在"普通路径"启用，特殊路径回退原函数 |
| 视图与预览/执行口径漂移 | 视图与预览共用同一 `PathJudgement`；现有 `test_m4_consistency.py` 扩展覆盖 |
| 分页后筛选/选择状态错乱 | 选择集按 id 保留 + `selectedMeta`；前端状态机测试与浏览器验收 |
| 契约变化影响现有调用方 | 新参数默认关闭（`groupsLimit=0` 全量），旧行为不变 |
| 性能回归 | 计数断言（不依赖机器速度），CI 可跑 |

---

## 附：关键代码位置（2026-12-01 按 `b2a8dbe` 校正）

- `dupfind/judgement.py:63 class PathJudgement`（`:91 protection_category`、`:95 protected_reason`、`:99 in_trash`）
- `dupfind/web/report_view.py:87 _group_payload`、`:240 build_view`
- `dupfind/report_filter.py:158 clusters_with_meta`、`:294 _cluster_in_trash`
- `dupfind/apply.py:232 _is_in_trash`、`:258 plan_group`
- `dupfind/protection.py:259 _subtree_reason`、`:314 protected_reason`、`:339 protection_category`
- `dupfind/safety.py:45 canonical`、`:60 CanonicalCache`
- `dupfind/web/server.py:714 read_report`
- `dupfind/web/static/js/results.js:170 filteredGroups`、`:1310 renderResults`
