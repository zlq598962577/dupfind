# 报告加载性能优化设计（v0.2）

> 状态：**方案 A 已实施**（2026-11-30），B/C 待定
> 关联问题：扫描 E 盘生成报告后重新打开程序，点击「最近结果」约 6 分钟才显示。

---

## 1. 实测数据

用仓库内 E 盘历史报告做分阶段计时（只读，未改代码）：

| 阶段 | `scan-20261125`（22.9MB） | `scan-20261106`（38.9MB） |
|---|---|---|
| 报告规模 | 21541 组 / 51628 文件 / 6105 目录 | 40564 组 / 89724 文件 / 6107 目录 |
| `load_report` 解析 | 0.73s | 2.10s |
| `load_effective_state`（状态 + manifest） | 0.01s | 未测（同量级） |
| **`build_view` 构建视图** | **133.4s** | 预计 4–5 分钟 |
| 视图 JSON 序列化 | 1.3s / **67.3MB** | 预计 ~130MB |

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
3. **一次性返回全部组详情**：67MB（38MB 报告约 130MB）的 JSON，`clusters`
   里又重复内嵌了 `files` 的全部文件对象，体积翻倍；前端只用得到首屏 20 组。

## 3. 方案 A：目录级判定缓存 + 判定去重（纯后端）

### 3.1 目标与约束

- 目标：`build_view` 从 133s 降到 **< 10s**（38MB 报告），且**不改变任何判定语义**。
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

### 3.4 预期收益

| 指标 | 现在 | 方案 A 后（估算） |
|---|---|---|
| `canonical()` 调用 | ~84 万次 | ~1.2 万次（6105 目录 × 2 类判定 + 特殊文件） |
| `_getfinalpathname` | 219,440 次 / 40s | ~1.2 万次 / ~2s |
| `build_view` | 133s | **3–8s** |
| 判定语义 | — | 完全不变（有等价性测试兜底） |

> 估算依据：本机 SSD 上 realpath 40s；E 盘上 realpath 更慢，但调用次数下降
> 两个数量级，同比缩减。其余 Python 开销（dict/路径拼接）随缓存命中一并消失。

**实施后实测**（同一批报告，只读）：

| 指标 | 实施前 | 实施后 |
|---|---|---|
| 22.9MB 报告 `build_view` | 133s | **约 11s**（多次 10.9–12.2s） |
| 38.9MB 报告 `build_view` | 预计 4–5 分钟 | **19.6s** |
| `_canonical_full` 调用（22.9MB） | 219,440 次 | **88–296 次** |
| 端到端 `GET /api/report`（38.9MB） | 分钟级 | **19.2s / 116MB payload** |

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
* 剩余 ~11–20s 是「为全部 4 万组构建完整 payload」的固有成本（对象构建 +
  67–116MB JSON），属于方案 B 的范围：分页后只为当前页构建详情，首屏
  可降到 1 秒级。

### 3.5 测试

- **等价性测试**（新增 `tests/test_view_judgement.py`，7 条）：
  - 随机/参数化目录与文件名（普通、`~`、尾随空格、盘符根、junction），
    逐条对比 `PathJudgement` 与逐文件原函数结果；
  - 用 `monkeypatch` 包住 `safety._canonical_full` 计数：合成分页报告
    （2000 组/4000 文件/200 目录）断言调用次数 ≤ 目录数 × 4 + 特殊文件数。
- **回归**：`test_web_plan.py`、`test_m6_protection.py`、`test_web_state.py`、
  `test_contracts.py`、`test_m4_consistency.py` 全绿。
- **端到端**：在同一份 E 盘报告上复测 `build_view` 时长，目标 < 10s。

## 4. 方案 B：摘要 + 分页（前后端契约调整）

方案 A 后 `build_view` 已可接受，但 67–130MB 的 payload 仍会让浏览器解析卡顿、
内存占用数百 MB。方案 B 让首屏只拿摘要与第一页组。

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

## 6. 实施顺序与验收标准

1. **A（1–2 天，已完成）**：实现 `PathJudgement` + 三处调用点 + 等价性/计数测试；
   验收：E 盘 38MB 报告 `build_view` < 10s（实测 19.6s，见 §3.4），全部现有测试通过，浏览器功能回归通过。
2. **B（2–4 天）**：API 分页/筛选 + 前端分页与选择状态重构；
   验收：首屏 payload < 2MB、打开到可交互 < 5s；筛选、全选、预览、处置、
   刷新状态、目录面板数字全部正确；旧报告（无 coverage 等字段）不受影响。
3. **C（可选）**：二次打开 < 1s。

## 7. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 目录级判定与逐文件判定不一致（安全语义） | 等价性测试 + 探针法只在"普通路径"启用，特殊路径回退原函数 |
| 视图与预览/执行口径漂移 | 视图与预览共用同一 `PathJudgement`；现有 `test_m4_consistency.py` 扩展覆盖 |
| 分页后筛选/选择状态错乱 | 选择集按 id 保留 + `selectedMeta`；前端状态机测试与浏览器验收 |
| 契约变化影响现有调用方 | 新参数默认关闭（`groupsLimit=0` 全量），旧行为不变 |
| 性能回归 | 计数断言（不依赖机器速度），CI 可跑 |

---

## 附：关键代码位置（2026-11-30 按 `ad7be0c` 校正）

- `dupfind/judgement.py:62 class PathJudgement`（`:90 protection_category`、`:94 protected_reason`、`:98 in_trash`）
- `dupfind/web/report_view.py:83 _group_payload`、`:215 build_view`
- `dupfind/report_filter.py:150 clusters_with_meta`、`:271 _cluster_in_trash`
- `dupfind/apply.py:200 _is_in_trash`、`:226 plan_group`
- `dupfind/protection.py:235 _subtree_reason`、`:290 protected_reason`、`:315 protection_category`
- `dupfind/safety.py:45 canonical`、`:60 CanonicalCache`
- `dupfind/web/server.py:679 read_report`
- `dupfind/web/static/js/results.js:168 filteredGroups`、`:959 renderResults`
