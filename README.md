# dupfind

Windows 单盘重复文件查找与清理工具。先看清楚，再动手。

它不会一上来就全盘哈希。先用「同大小 + 文件名包含关系」筛出可疑副本，再对这批候选做头尾采样和全量哈希确认，最后把确认重复的文件**移入隔离区**而不是直接删除——随时可以还原。

```
遍历 → 排除过滤 → 按 size 分桶 → 文件名词元包含判定 → 头尾采样 → 全量哈希 → 确认分组
```

v0.2 的五个承诺：

1. **只在本机** — Web 服务默认只监听 `127.0.0.1`，扫描、预览、处置、还原全部在本地完成；运行时不访问外部网络，也没有遥测。
2. **扫描只读** — 扫描阶段不修改任何被扫描的文件；处置只做「移动」，并且先移入隔离区。
3. **敏感路径不放行** — `Windows`、`Program Files`、`ProgramData`、系统根文件永不移动；`%LOCALAPPDATA%`、`%APPDATA%` 等程序数据默认不动，Web 不提供放行入口。
4. **不可逆动作先给事实** — 清空隔离区前先给文件数、可释放量、批次与未登记文件提示；Web 必须勾选「我已知晓，无法恢复」并点危险按钮，CLI 还必须输入 `DELETE`。
5. **预览即执行** — Web 预览签发的 `planToken` 是执行的唯一凭据；预览后报告、保留项、忽略清单或保护策略发生变化，一律返回 409，要求重新预览。

## 为什么这样设计

磁盘里的重复文件，绝大多数是「另存为」「复制备份」「微信/QQ 自动重命名」的产物，它们有个共同特征：**大小完全一致，文件名之间存在包含关系**（`报告.pdf` / `报告-副本.pdf`）。利用这一点，可以把需要哈希的文件从几十万个降到几百个。

三条原则贯穿始终：

1. **扫描只读、处置可撤销** — 扫描不修改任何文件；处置先把副本移入隔离区，随时可还原
2. **误报优先于漏报** — 宁可少报，不可误删
3. **过程透明** — 跳过、拒绝访问、疑似、确认，全部计数并可见

## Web 界面（推荐日常使用）

### 安装

**普通用户**：下载 `dupfind-<版本>-setup.exe` 双击安装。装到 `%LOCALAPPDATA%\Programs\dupfind`，不需要管理员权限，也不需要预装 Python。卸载默认保留扫描报告与隔离区记录。

**从源码**：见本文「从源码运行」一节。

### 启动

安装版双击 `dupfind`（`dupfind.exe`）；源码运行时用 `dupfind-web` 或 `dupfind-app`：

```powershell
dupfind-web --port 8123
```

打开 <http://127.0.0.1:8123>。`dupfind-app` 会复用已在运行的实例并自动打开浏览器：未设置 `DUPFIND_PORT` 时，它在 8123–8142 内寻找已有实例，找不到才启动新服务。直接运行 `dupfind-web` 时，端口被占用会在同一端口段内改试下一个，最多尝试 20 个端口（到 8142 为止）。

`dupfind-web` 的参数只有三个：`--host`（默认 `127.0.0.1`）、`--port`（默认 `8123`）、`--report-dir`（默认 `%LOCALAPPDATA%\dupfind\reports`，不可写时退回工作目录的 `dupfind-reports`）。`dupfind-app` 不需要参数，自动化场景可用环境变量 `DUPFIND_PORT` 固定探测端口。

### 从启动到清理：一条完整用户旅程

1. **选择文件夹** — 顶部「扫描」页给出本机固定盘/可移动盘按钮，也可以手动输入文件夹路径，或点「最近使用」。网络盘不会出现在盘符列表里；需要手动输入路径时，必须是本地盘符路径。
2. **按推荐设置扫描** — 「扫描设置（已按推荐设好）」默认折叠，展开后有三种查找方式：
   - **按内容核对**（默认）— 忽略文件名规则，所有同大小文件都进入逐字节比对，最完整；
   - **只看文件名** — 先用文件名规则收窄候选，再比对候选内容；更快，但名字完全不像的改名副本可能漏掉；
   - **跳过内容校验** — 只按名字 + 大小给出「疑似」，结论不能用于清理。

   可调最小大小与递归深度。扫描只读，页面上有常驻声明。
3. **扫描中** — 显示阶段、已查看文件数、候选组/确认组、排除数、拒绝访问数、已用时间和当前提示；可以随时取消。遍历阶段文件总数未知，不显示剩余时间。
4. **完成页** — 先给结果（找到多少组、还能清理多少空间），再展开「这次扫描看到了什么」覆盖账：同大小文件、已完整核对、未核对，以及按原因分组的跳过面板。旧报告没有覆盖记录时明确写「旧结果没有覆盖记录」，绝不补 0。
5. **看结果** — 结果页顶部只保留一个主数字「还能清理 X」。下方可按类型（图片/文档/视频/音频/其他，程序数据默认折叠）、处置状态（待处理/已处置/已忽略/全部）、扫描结论（确认/疑似/硬链接）筛选；支持搜索、最小可节省、只看大件、五种排序（默认可节省降序）。组卡展开后有「将保留 / 将移走」并排视图、人话判定依据、复制路径、忽略此组、还原此组。每个物理簇都有「保留这份」单选，可逐组改选保留项（不影响全局策略）；受保护组标 `受保护 · N` / `全受保护` 并禁用勾选。
6. **加入清理清单** — 可勾选的是确认组且至少有两个物理簇、且至少有一个可移动簇；一次最多 100 组。「本页 20 组」「当前筛选前 10 组」分批加入，清单抽屉汇总组数、将移走文件数、可释放空间和隔离区路径。
7. **预览** — 「预览并处置」给出逐组保留项、将移动文件、按目录/扩展名聚合、缺失文件、跳过原因和预计耗时；「逐组明细」可展开核对每组保留哪份、移走哪些文件。规模超过 20 个文件、1 GiB 或 100 组时，需要在预览弹窗里输入 `DELETE` 才能继续。
8. **执行** — 文件按 `<隔离区>\<盘符>\<相对路径>` 镜像移入隔离区。进度框显示逐组进度；完成后可以直接「还原本次处置」或「清空隔离区」。
9. **隔离区中心与还原/清空** — 顶部「隔离区」常驻入口显示本结果可还原的文件数。详见下一节。

### 隔离区中心

隔离区页面展示：

- 隔离区路径；
- **本结果可还原**的文件数、对应大小、已在原处的文件数；
- 其他结果批次、无法读取的记录、超出统计上限等提示；
- 批次卡片：路径、可还原文件、大小、来源组数、缺失/冲突数量。

这里必须说清口径：页面上的数字是**本结果可还原的文件**，不是隔离区总大小。清空隔离区会连同**未登记文件**和**其他结果的批次**一起永久删除，弹窗里会明确提示「那些不在上面的数字里」。

清空确认使用「事实 + 勾选 + 按钮」：先列出隔离区路径、本结果可还原文件数、其他结果批次，再要求勾选「我已知晓，无法恢复」，勾选后「永久删除隔离区内容」按钮才可用；取消按钮默认聚焦，避免回车误删。清空后才显示实际释放量。

### 还原

还原入口有三处，作用范围都是「当前报告」，不会动隔离区里其他报告的批次：

- 已处置 / 部分处置组卡片上的 **还原此组**：只还原这一组（含该组更早批次）；
- 状态横幅上的 **还原本结果已处置…**：批量撤销本报告的全部处置；
- 处置进度框里的 **还原本次处置**：撤销刚完成的这一次任务涉及的组。

每次还原都会先弹预览（组数、文件数、字节、隔离区路径、缺失/已在原处/冲突数量），完成后自动刷新处置状态。冲突处理默认「跳过」，可选「保留两者（自动改名）」；**Web 不提供覆盖**。无 `report` 字段或相对路径的旧 manifest、以及分布在多个隔离区的组，Web 会提示改用 CLI 还原。

### 保护范围（只读，无放行面板）

保护判定在服务端完成，Web 端没有「允许移动敏感路径」的开关：

- **硬保护**：盘符根下的 `Windows`、`Program Files`、`Program Files (x86)`、`ProgramData`、`$Recycle.Bin`、`System Volume Information` 等系统目录，以及 `pagefile.sys` 等系统根文件。不可关闭、不可豁免。
- **软保护**：`%LOCALAPPDATA%`、`%APPDATA%` 整树默认不移动。组内同时有程序数据和普通副本时，保留程序数据那份、只移走普通副本；两份都在受保护目录时整组跳过。
- **扫描跳过**：`%LOCALAPPDATA%\Temp`、`%TEMP%`、`%TMP%` 默认不扫描；用户用 `--no-exclude` 强制扫描后，这些临时文件仍可正常清理，不算「程序数据」。
- 配置文件级能力保留：`[protect]` 可以追加软保护目录或豁免目录，但内置项删不掉，Web 不提供按钮，也不在界面文案里教用户改 TOML。`[protect] enabled = false` 可以关闭软保护（仅配置文件能力，Web 无开关）；硬保护不受影响。

接口数据里会带 `protection` 摘要，以及每个文件的 `protection`（`hard`/`soft`/`program_data`）与 `movable` 字段，供调用方解释「为什么这个文件不能动」。Web 结果页据此给受保护组打 `受保护 · N` / `全受保护` 标签、写明不可处置原因，并禁用全受保护组的勾选；放行开关仍然没有——受保护文件不会被移动，需要清理只能走服务端保护规则之外的路径。

### 基准目录（`[reference]`）

基准目录是「以它为基准」的保留优先级，**不是保护**：它不阻止清理别处的副本，也不影响扫描，只决定组内保留哪一份。

```toml
[reference]
# 子目录继承；必须是本地盘符绝对路径，不能是盘符根
dirs = ["F:\\照片库", "E:\\备份\\原始资料"]
```

- 组内有一份位于基准目录、其余在别处时：基准目录那一份**一定保留**，只移走别处的副本。结果页给这一份标「基准目录，将保留」，组卡上基准簇不可勾选。
- 组内有两份及以上位于基准目录时无法确定保留哪一份，整组跳过；组内既有受保护路径又有基准目录副本时同样整组跳过（两份都不能动）。
- 强制在服务端完成：预览生成 keeper、执行前重跑 `plan_group`、移动前 `_precheck` 三层都会拒绝移动基准目录里的文件，前端只负责展示。
- 基准目录不参与保护版本摘要（`policySha256`），改动它不会让已生成的预览失效；处置一致性由执行端按令牌重跑计划保证。与 `[protect] enabled = false` 无关：基准目录是用户显式写下的保留意图，不会被软保护开关关掉。

### 任务、报告历史与门禁

- **任务**卡片消费 `/api/tasks`：刷新页面后会接管仍在运行的扫描/处置，继续显示进度；进程重启后任务列表为空，不会假装还在跑。
- **报告历史**卡片消费 `/api/reports`：列出报告目录下的 `.json` 文件（排除内部 `.state.json`，按修改时间倒序，默认最多 20 份），每行显示扫描根目录、开始时间、耗时、组数、可节省空间与处置状态摘要，点击即可重开。
  - 超过 24 小时的结果标记 **已过期**，时间无法确认的标记 **时间未知**，`partial` 报告标记 **不完整**：这些结果仍可查看与还原已处置文件，但不能再发起新的清理；徽标由服务端判定（`freshness`/`canClean`），前端只如实展示。
  - 列表只读每份报告的文件前缀取元数据、只读报告旁的 `.state.json` 取处置摘要，不会为统计重新解析整份报告；旧报告没有 `scan.summary` 时组数显示「未知」。
  - 每行右侧的 **删除** 会先二次确认，说明「只删除这份报告文件，不会删除隔离区里的任何文件」。删除只删报告目录内的直接子文件（连同它自己的 `.state.json`），越界路径、符号链接/junction 与跨盘路径一律由服务端拒绝。
- **门禁横幅**：报告超过 24 小时或时间无法确认、`partial` 报告、报告内容变化等情况下，页面会常驻提示；此时仍可查看结果、还原已处置文件，但清理入口关闭。需要重新扫描后再清理。
- **按目录查看 / 忽略**：结果页可把某个目录加入忽略清单，当前视图立即隐藏该目录下的文件，后续扫描也会跳过。忽略清单默认是工作目录的 `dupfind-ignore.json`。

### 退出与本地 API 门禁

顶栏 **退出** 按钮调用 `POST /api/quit`，关闭本地服务；只有本机请求能到该端点。

Web 服务对写操作（`POST`/`PUT`/`PATCH`/`DELETE`）要求：

- `Host` 是 loopback 主机名（按 `--host` 实际监听地址放行），挡住 DNS rebinding；
- `Origin` 缺失或是 loopback，挡住跨站请求；
- 带 `X-Dupfind-Client: web` 请求头。这是非简单头，跨站请求必须先过 CORS 预检，而本服务不返回 CORS 头，所以预检必然失败。

`GET` 只校验 Host，不要求自定义头。Web 没有账号鉴权，不要用 `--host 0.0.0.0` 把它暴露到局域网。

## CLI

### `scan <root>`

扫描单个卷（只读），生成 JSON 报告。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--out` | `dupfind-report.json` | 报告输出路径 |
| `--min-size` | `1KB` | 小于该大小不参与（`0` 表示不限） |
| `--max-depth` | 不限 | 递归深度 |
| `--exclude-add` | 无 | 追加排除 glob，可多次 |
| `--no-exclude` | false | 关闭全部排除规则（含 Temp 等默认扫描跳过） |
| `--ignore-file` | 工作目录 `dupfind-ignore.json` | 目录忽略清单路径 |
| `--no-ignore` | false | 本次不应用目录忽略清单 |
| `--show-excluded` | false | 逐条打印被跳过的路径 |
| `--exclude-dry-run` | false | 只遍历并汇总将被跳过的路径（配合 `--show-excluded` 逐条打印），不生成分组、不写报告 |
| `--sample-size` | `4KB` | 头尾采样大小 |
| `--no-hash` | false | 只做名字+大小筛选，结论为 `suspect` |
| `--content-only` | true | 按内容核对（默认）：忽略名字规则，所有同大小文件进入哈希 |
| `--fast` | false | 快速模式：退回名字规则预筛候选，可能漏掉改名副本；与 `--content-only` 互斥 |
| `--threads` | `4` | 哈希并发数 |
| `--cache` | `.dupfind-cache` | 哈希缓存文件路径 |
| `--no-cache` | false | 禁用缓存 |
| `--json` | false | 只输出 JSON 摘要到 stdout |
| `--config` | 工作目录 `dupfind.toml` | 配置文件路径 |
| `--verbose` | false | 输出逐阶段耗时 |

示例：

```powershell
dupfind scan E:\ --out E:\reports\scan.json
dupfind scan E:\照片 --fast --min-size 1MB --threads 8
dupfind scan E:\ --exclude-dry-run --show-excluded
dupfind scan E:\ --json
```

> `scan` 默认按内容核对（忽略名字规则，所有同大小文件进入哈希）。只想先快速过一遍、且能接受漏掉改名副本时，加 `--fast` 退回名字规则预筛；`--content-only` 仍是显式开关，与 `--fast` 不能同时给出。

### `apply <report>`

基于报告批量处置。**默认 dry-run**，只打印计划动作。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--trash` | `<盘符>:\_dupfind_trash` | 隔离区目录；必须与源文件同盘 |
| `--keep` | `ask` | `shortest` / `newest` / `ask` |
| `--dry-run` / `--no-dry-run` | dry-run | 是否实际移动 |
| `--yes` | false | 跳过逐页确认；`ask` 在非交互模式下按 `shortest` 处理 |
| `--page` | `10` | 每页分组数 |
| `--min-savings` | `0` | 只处理可节省空间达到阈值的组 |
| `--no-verify-content` | false | 跳过移动前的头尾采样复核 |
| `--ignore-file` | 工作目录 `dupfind-ignore.json` | 目录忽略清单路径 |
| `--no-ignore` | false | 本次不应用目录忽略清单 |
| `--no-state` | false | 不跳过已处置/已忽略的组（状态文件与磁盘不一致时用） |
| `--config` | 工作目录 `dupfind.toml` | 配置文件路径 |

交互模式下按页展示，输入指令：`k` 本页全部处理 / `s` 本页跳过 / 本页组号（如 `1`–`10`）逐组选择 / `a` 全部剩余 / `p` 上一页 / `q` 退出。

```powershell
# 先看计划（默认 dry-run）
dupfind apply E:\reports\scan.json --trash E:\_dupfind_trash --keep shortest --yes

# 确认后实际移动
dupfind apply E:\reports\scan.json --trash E:\_dupfind_trash --keep shortest --yes --no-dry-run
```

### `restore <manifest|目录>`

把隔离区里的文件还原到原位置。传目录时处理其中全部 manifest。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--dry-run` / `--no-dry-run` | dry-run | 是否实际还原 |
| `--on-conflict` | `skip` | 原位置已有文件时：`skip` / `rename` / `overwrite` |
| `--report` | 无 | 只还原 `report` 字段指向该报告（绝对路径）的 manifest；不指定时还原整个隔离区 |

```powershell
dupfind restore E:\_dupfind_trash --no-dry-run
dupfind restore E:\_dupfind_trash --report E:\reports\scan.json --on-conflict rename --no-dry-run
```

还原是幂等的，重复执行不会出错。apply 期间每个动作先写 journal 再移动，所以即使进程被强杀，也能从 journal 完整还原——包括「移动已完成、状态还停在 pending」这种最窄的时间窗口。传目录时也会一并发现只有 journal、快照尚未落盘的 manifest。

还原前会校验 manifest 里的 `dst` 必须与 `src` 构成隔离区的镜像路径（`<trash>\<盘符>\<相对路径>`，允许 `.dupfind-N` 冲突后缀）。新格式 manifest 还记录了 `dstBase` 与 `conflictIndex`，还原时按记录精确重建期望 `dst` 并逐字比较，不再接受「形状对但序号不同」的路径；不含这两个字段的旧 manifest 仍按形状校验。因此一份随手伪造的 manifest 不能把隔离区里**路径形状不符**的文件搬到任意位置，也不能用「base 对、序号随手写」的记录去认领别的冲突后缀文件。这层校验只保证记录自洽，不保证记录可信：manifest 若被伪造者按目标文件的真实序号改写，校验照样通过——防篡改边界见 `docs/contracts-v0.2.md` §4.3。

`--report` 只匹配绝对路径；更早版本写入的相对 `report` 无法可靠归属，这类旧批次仍可用整区还原。Web 端按组还原时还会核对 manifest 动作的 `src` 是否属于当前报告的该组，防止报告重扫后组号错位。

### `empty <trash>`

清空隔离区，真正释放磁盘空间。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--dry-run` / `--no-dry-run` | dry-run | 是否实际删除 |
| `--purge-manifests` | false | 连 manifest 一并删除（默认保留便于追溯） |
| `--yes` | false | 跳过 `DELETE` 确认 |
| `--adopt` | false | 为旧版隔离区补身份标记（只认领，不删除）；之后 Web 才能生成指纹 |

```powershell
dupfind empty E:\_dupfind_trash --no-dry-run
dupfind empty E:\_dupfind_trash --no-dry-run --purge-manifests --yes
dupfind empty E:\_dupfind_trash --adopt
```

旧版本创建的隔离区没有 `.dupfind-trash.json`，Web 因无法生成指纹会禁用清空/还原。先运行 `dupfind empty <隔离区> --adopt` 认领（只写标记，不删除任何文件），再刷新 Web；`--adopt` 不能与 `--no-dry-run` 同时使用。

拒绝清空盘符根目录、系统目录、junction，以及目录根下没有 dupfind manifest/marker 的普通目录——那不是隔离区，多半是路径写错了。`--adopt` 同样只接受能由旧 manifest/journal 证明身份的目录，不会给任意资料目录「祝福」。payload 删除失败时会保留全部 manifest，那些文件还能靠它还原。

### `version`

```powershell
dupfind version
# dupfind 0.2.0（报告格式 v1）
```

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功，发现了重复组（确认或疑似）/ 有文件被处理 |
| 1 | 成功，没有发现重复组 / 没有可处理的动作 |
| 2 | 参数错误、配置错误、隔离区不可用、运行失败 |
| 3 | 报告文件格式/版本不匹配（含 `partial` 报告被 `apply` 拒绝） |
| 130 | 用户中断扫描（已保存部分结果，`partial=true`） |

## 报告格式 v1

报告是普通 JSON，`version` 固定为 `1`。旧报告可以继续读取；新增字段一律是可选字段，读取端不得因为缺字段就补 0。

```json
{
  "version": 1,
  "scan": {
    "root": "E:\\照片",
    "startedAt": "2026-11-30T10:00:00+08:00",
    "durationMs": 227136,
    "filesScanned": 208075,
    "excludedDirs": 72,
    "excludedFiles": 25064,
    "accessDenied": 0,
    "errors": 0,
    "partial": false,
    "options": {
      "mode": "name",
      "minSize": 1024,
      "maxDepth": null,
      "sampleSize": 4096,
      "threads": 4,
      "excludeAdd": [],
      "ignoreDirs": ["E:\\Games"],
      "noExclude": false,
      "hashAlgorithm": "blake3",
      "toolVersion": "0.2.0",
      "configSource": null,
      "protection": {
        "schemaVersion": 1,
        "enabled": true,
        "policySha256": "…",
        "builtinVersion": 1
      }
    },
    "exclusions": [
      {"code": "extension", "label": "扩展名黑名单", "kind": "file", "dirs": 0, "files": 25064, "filesKnown": true}
    ],
    "coverage": {
      "sameSizeFiles": 21,
      "nameFilteredOut": 15,
      "sampleOnly": 1,
      "contentCompared": 3,
      "contentCompareFailed": 0,
      "shared": 1,
      "hashSkipped": 0,
      "unprocessed": 1
    }
  },
  "groups": [
    {
      "id": 1,
      "status": "confirmed",
      "size": 812565376,
      "savingsBytes": 812565376,
      "files": [
        {
          "path": "E:\\照片\\supermap.zip",
          "normalizedName": "supermap-idesktop-11.0.2-win64-bin",
          "mtime": "2023-11-01T17:13:30+08:00",
          "fileId": "0xD4A3662C000600000001D9D9",
          "shared": false,
          "unstable": false,
          "sizeOnDisk": 812565376
        },
        {
          "path": "E:\\备份\\supermap-副本.zip",
          "normalizedName": "supermap-idesktop-11.0.2-win64-bin",
          "mtime": "2023-11-01T17:13:30+08:00",
          "fileId": "0xD4A3662C000600000001D9DA",
          "shared": false,
          "unstable": false,
          "sizeOnDisk": 812565376
        }
      ]
    }
  ]
}
```

`status` 有三种：

- `confirmed` — 采样一致且全量哈希相同
- `suspect` — 仅通过名字+大小筛选（`--no-hash` 模式，或扫描被中断）
- `shared` — 硬链接，不占额外空间，无需处置

`groups` 按 `savingsBytes` 降序。

### 生效参数（`scan.options`，可选）

记录「这份结果是怎么来的」，供事后排查；v0.2 的 Web 界面不单独展示这份快照，旧报告缺少该字段时也不会补默认值。`mode` 是引擎实际执行的口径：

- `name` — 名字筛候选 + 全量内容比对；
- `content` — 忽略名字规则，所有同大小文件比对；
- `no_hash` — 只做名字+大小，结论为 `suspect`。

`protection` 是本次扫描生效的保护策略版本，处置时用来比对「保护范围是否变了」。

### 跳过明细（`scan.exclusions`，可选）

按稳定分类码聚合的排除命中，读取端据此按分类解释「为什么跳过」。`kind=dir` 的条目没有枚举子树，文件数不可知，因此 `filesKnown=false`，读取端不得把未知当成 0。Web 视图会原样带上该字段，v0.2 界面尚未把它渲染成单独面板。

分类码：`system_dir`、`dir_name`、`glob`、`ignore_dir`、`hidden_system`、`extension`、`root_file`、`reparse_point`、`too_small`、`max_depth`、`protected_skip`（默认不扫描的临时目录）。

### 覆盖账（`scan.coverage`，可选）

可选字段，报告 `version` 仍为 1；旧报告没有该字段时，Web 显示「旧结果没有覆盖记录」，绝不补 0。它把「同大小文件最后怎么处理了」记成七个互斥分区，七项之和恒等于 `sameSizeFiles`：

| 分区 | 含义 |
|---|---|
| `nameFilteredOut` | 同大小，但文件名规则未命中，未做内容比对 |
| `sampleOnly` | 只做了头尾采样，未做全量比对 |
| `contentCompared` | 完成全量内容比对（相同或不同都算） |
| `contentCompareFailed` | 内容比对读取失败 |
| `shared` | 硬链接（同一物理文件） |
| `hashSkipped` | 用户选择跳过哈希（`--no-hash` 且组被完整处理） |
| `unprocessed` | 扫描未完成/取消，或未处理 |

`sameSizeFiles` 只统计「所在大小桶成员数 ≥ 2」的文件；`partial` 报告里它只是「已发现部分」。

### 24 小时时效、partial 与路径约束

- **24 小时时效（Web 处置入口）** — 报告只有落在 `[startedAt, startedAt + 86400)` 内才允许预览/处置；恰好 86400 秒即过期。缺失、空串、非法时间或未来时间都按 `age_unknown` 处理。过期或时间不可确认时，查看、忽略、还原仍可用，该报告的预览/处置入口关闭并返回 `report_expired`；隔离区清空不依赖报告年龄。CLI 不按报告年龄拒绝（用户显式指定报告）；CLI 的 `apply` 同样拒绝 `partial` 报告。
- **partial 只读** — `scan.partial=true` 表示扫描未完成。Web 端对该报告只能查看结果与还原，不能清理（`report_partial`）；CLI `apply` 直接拒绝（退出码 3）。
- **报告与路径不可越界/跨盘** — Web 加载报告时要求 `.json` 且不超过 256 MB；报告内每个文件路径必须是本地盘符绝对路径，不接受 UNC、`\\?\` 扩展前缀或 `..` 逃逸。路径不合法时整份报告拒绝处置（Web `report_invalid` 422 / CLI 退出码 3）。隔离区必须与源文件同盘，跨卷移动直接拒绝；默认隔离区由扫描根盘符派生，绝不跨盘。
- **报告身份** — Web 在预览与执行时用 `path + size + mtimeNs + scanStartedAt`（≤64 MiB 的报告再加 `sha256`）比对同一份报告；预览后报告被重扫或覆盖会得到 `report_changed`，正在写入则是 `report_changing`。

## 预览即执行：planToken 链路

**用户视角一句话**：预览里看到的文件、保留项和数字，就是执行时会动的全部内容；预览之后只要报告、保留项、忽略清单或保护策略有任何变化，执行都会被拒绝，要求重新预览。

**技术视角一句话**：预览时服务端把完整 `PreparedPlan`（`PlanToken` + 报告指纹 + 隔离区 + 策略 + 忽略清单快照 + 预览时已处置组）存进 `PreparedPlanStore`（TTL 30 分钟、最多 32 份），执行请求只接受 `{planId, planToken, confirm}`；服务端逐字段比对令牌、重新校验报告指纹/24h/partial/保护版本/忽略清单/处置状态，再按令牌重跑唯一 resolver `plan_group`，全部通过后才原子 `claim` 并起线程。

会返回 409、要求重新预览的变化：

| 变化 | 错误码 |
|---|---|
| 报告 `size/mtimeNs/scanStartedAt` 变化 | `report_changed` |
| 报告正在被改写 | `report_changing` |
| 报告超过 24h 或时间不可确认 | `report_expired` |
| 报告 `partial=true` | `report_partial` |
| 令牌被改、保留项变化、策略或保护版本变化 | `plan_changed` |
| 忽略清单或处置状态在预览后变化 | `plan_changed` |
| 令牌过期、已执行、不存在 | `preview_required` |
| 隔离区正被另一个任务占用 | `trash_busy`（计划不消耗，可稍后重试） |

令牌路径只是「预览时看到的那组路径」，不访问文件系统；受保护、在隔离区、物理簇不完整等实时判定仍由执行层完成。`digest` 不是签名，真正的安全边界是服务端预置计划 + 锁内复核 + 本地 API 门禁。

还原同理使用 `restoreToken`：预览时冻结隔离区指纹与 manifest 签名；执行先取 `TrashLock`，锁内重新枚举并比对，任何变化返回 `restore_changed`。清空也可以携带 `TrashFingerprint`，锁内不一致返回 `trash_changed`。

## 安全机制

**扫描阶段**不写任何被扫描文件。**处置阶段**有以下保护：

1. **隔离而非删除** — 文件按 `<trash>\<盘符>\<相对路径>` 镜像存放，manifest 记录每个动作。隔离区本身被默认排除规则跳过，且**隔离区里的副本永不被选作保留项**——否则「活文件被移进隔离区、保留项又在隔离区」，随后 `empty` 会把唯一的数据删光。
2. **系统目录与程序数据保护** — 硬保护路径永不移动，优先级高于 `--keep` 策略；软保护路径默认不移动，组内保留受保护那份、只移走普通副本。
3. **内容复核** — 移动前对「待删 vs 保留」各做一次头尾 4 KB 采样比对，挡住扫描后被改动的情况（可用 `--no-verify-content` 关闭，Web 默认开启）。
4. **路径校验** — 报告内路径拒绝 `..` 逃逸、UNC、扩展前缀与非法盘符；隔离区 `dst` 必须位于 manifest 所在隔离区内，且与 `src` 构成镜像路径；trash 根目录一律由 manifest 文件的实际位置推导，不采信文件里声明的值；跨卷移动拒绝。
5. **不跟随链接** — `empty` 既不跟随也不删除隔离区内的符号链接/junction（包括清理空目录时），避免删到隔离区之外。
6. **清空保护** — `empty` 拒绝清空盘符根目录、系统目录、junction，以及根目录下既没有 dupfind manifest、也没有隔离区 marker 的普通目录；实际执行要求输入 `DELETE`（Web 用勾选 + 危险按钮）。
7. **隔离区身份标记** — dupfind 新建隔离区时写 `.dupfind-trash.json`；`empty` 只接受带标记、或自指 manifest/journal 能证明身份的目录。给已有目录补标记等于把它「祝福」成可被清空的区域，因此 `ensure()` 拒绝把含用户资料的目录当隔离区。
8. **还原绝不覆盖** — 非覆盖模式先 `os.rename`，失败再走不带 `REPLACE_EXISTING` 的 `MoveFileExW`；只有显式 `--on-conflict overwrite`（仅 CLI）才会覆盖，`rename` 冲突后缀也走无覆盖移动。
9. **实际释放口径** — 清空时按物理文件（`VolumeSerialNumber + FileId`）聚合，只有组内所有硬链接都被删除才计入「实际释放」；有外部链接时单独列出，不虚报。逻辑大小与物理占用分列，不拿 `st_size` 之和冒充释放量。
10. **报告 24 小时时效** — Web 的预览/处置入口要求报告在 `[startedAt, startedAt+86400)` 内；过期或时间不可确认的报告只关闭该报告的清理入口，查看、忽略、还原以及隔离区清空不受影响。
11. **本地 API 门禁** — Web 只接受 loopback Host，跨站 Origin 与非浏览器客户端（缺 `X-Dupfind-Client`）的写请求一律 403，挡住 DNS rebinding。
12. **预览/还原令牌** — 执行只认服务端预置的计划或还原令牌；报告、keeper、忽略清单、保护策略或隔离区在预览后变化一律 409，且 409 在取锁、写状态、起线程之前返回。

系统目录的判定基于**规约后的真实路径**，因此下列写法同样会被识别并拦截：

| 写法 | 说明 |
|---|---|
| `C:\WINDOWS` | 大小写不敏感 |
| `C:\Windows ` | 尾随空格，系统会静默剥掉 |
| `C:\Windows.` | 尾随点，同上 |
| `C:\PROGRA~1` | 8.3 短名，指向 `Program Files` |
| `\\?\C:\Windows` | 扩展长度前缀 |

## 排除规则与配置

三层，均可配置：

1. **目录黑名单** — `<盘符>:\Windows`、`Program Files`、`ProgramData`、`$Recycle.Bin` 等；任意层级的 `.git`、`node_modules`、`.venv`、`__pycache__`、`_dupfind_trash`、`dupfind-reports` 等
2. **文件级过滤** — `.dll .exe .sys .msi .cab .mui .pdb .tmp .log .etl .dmp`；隐藏+系统属性同时具备的文件；`pagefile.sys` 等系统根文件
3. **用户自定义** — `dupfind.toml`、`--exclude-add <glob>`，以及目录忽略清单

```toml
[exclude]
systemDirs = ["Windows", "Program Files"]
anyLevelDirs = [".git", "node_modules"]
extensions = [".dll", ".exe"]
rootFiles = ["pagefile.sys"]
globs = ["*.bak"]

[files]
copyMarkers = ["副本", "复制", "copy", "_1"]

[scan]
minSize = "1KB"
sampleSize = "4KB"
threads = 4

[apply]
page = 10
keep = "ask"

[protect]
# 追加到内置软保护（%LOCALAPPDATA%、%APPDATA%）
soft = ["F:\\Games"]
# 追加到默认不扫描的临时目录
scanSkip = ["F:\\BigCache"]
# 软保护豁免（仅配置文件能力，Web 不提供入口）
exempt = ["C:\\Users\\me\\AppData\\Local\\SomeApp"]
enabled = true

[reference]
# 基准目录：其中的文件视为「原件」，处置时一定保留这一份（不是保护，见上文）
dirs = ["F:\\照片库", "E:\\备份\\原始资料"]
```

保护目录必须是本地盘符绝对路径，不能是盘符根；相对路径、UNC、`\\?\` 扩展前缀、尾随空格/点与 Windows 保留设备名都会被拒绝，路径中的 `..` 会先折叠再校验。`[reference] dirs` 使用同一套校验。`enabled = false` 会关闭软保护（硬保护仍然生效），但基准目录不受影响。CLI 遇到非法配置直接退出码 2；Web 启动时配置解析失败会回退到默认配置（这也是 `dupfind.toml` 写错时界面看起来「保护范围变少」的原因）。

目录忽略清单是独立文件 `dupfind-ignore.json`（默认工作目录，Web 与 CLI 共用）：

```json
{
  "version": 1,
  "directories": ["F:\\Games", "E:\\WPS Office"]
}
```

忽略只用于「不展示、不处置」，不是安全护栏：即使清单被清空或损坏，受保护路径检查、内容复核与 manifest 仍然生效。

## 硬链接与可节省空间

同一物理文件通过硬链接出现在多个路径时，只占一份磁盘空间。工具用 `VolumeSerialNumber + FileId` 识别它们：

- 整组都是同一物理文件 → `status=shared`，`savingsBytes=0`
- 混合场景（1 个独立副本 + 若干互为硬链接的文件）→ 按**物理簇**计算，保留一簇、移走其余簇，可节省空间按实际占用计算

硬链接簇要么整簇保留、要么整簇移走，不会只移动其中一部分。

## 从源码运行

需要 Windows 与 Python 3.11+（CI 覆盖 3.11/3.12/3.13，打包固定 3.12）。PATH 上没有 `python` 时用完整路径调用。

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e ".[web]"
# 需要跑测试/ruff 时再加：
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

可选依赖：

- `blake3` — 更快的哈希算法（缺失时自动退回 SHA-256）
- `web` — 本地可视化界面（FastAPI + uvicorn）
- `dev` — 测试与静态检查（pytest、固定版本的 ruff、mypy、pre-commit）

只跑 CLI 时 `pip install -e .` 即可；需要 Web 再加 `[web]`。

安装后会得到三个入口：

| 命令 | 作用 |
|---|---|
| `dupfind` | CLI（`scan` / `apply` / `restore` / `empty` / `version`） |
| `dupfind-web` | 本地 Web 服务，需手动打开浏览器 |
| `dupfind-app` | 启动器：单实例复用、延迟打开浏览器，安装包双击的就是它 |

也可以不安装入口，直接用模块运行：

```powershell
.venv\Scripts\python.exe -m dupfind --help
.venv\Scripts\python.exe -m dupfind.web --port 8123
.venv\Scripts\python.exe -m dupfind scan E:\ --out E:\reports\scan.json
```

`dupfind-web` 支持 `--host` / `--port` / `--report-dir`，`--help` 可查看完整说明。

## 打包安装包

需要 PyInstaller 与 Inno Setup 6（两者都免费，含商业用途）：

```powershell
winget install JRSoftware.InnoSetup
.venv\Scripts\python.exe -m pip install pyinstaller
```

然后一条命令出安装包：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -Version 0.2.0
```

worktree 或外部虚拟环境用 `-Python` 指定解释器：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 `
  -Version 0.2.0 `
  -Python F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe
```

流程（对应 `packaging/build.ps1`）：

1. pytest（`--basetemp` 固定到仓库盘）+ ruff 固定规则；
2. PyInstaller 按 `packaging/dupfind.spec` 打 onedir，两个入口：`dupfind.exe`（GUI）与 `dupfind-cli.exe`；
3. 打包后的 `dupfind-cli.exe version` 冒烟；
4. Inno Setup 编译 `packaging/dupfind.iss`；
5. `packaging/smoke_packaged.py` 做静默安装、无 Python PATH 启动、`/api/meta` 200、单实例、卸载冒烟。

产物：

| 产物 | 路径 |
|---|---|
| 免安装目录 | `dist\dupfind\`（两个 exe + `_internal\`） |
| 安装包 | `dist\installer\dupfind-<版本>-setup.exe`（约 23 MB） |

单独跑冒烟脚本（可验证升级）：

```powershell
.venv\Scripts\python.exe packaging\smoke_packaged.py dist\installer\dupfind-0.2.0-setup.exe
.venv\Scripts\python.exe packaging\smoke_packaged.py dist\installer\dupfind-0.2.0-setup.exe --previous dist\installer\dupfind-0.1.1-setup.exe
```

> 上面两条命令里的安装包**要先用 `build.ps1` 构建出来**。仓库里 `dist\` 已被 `.gitignore` 忽略，当前主工作区 `dist\installer\` 只有 `dupfind-0.1.0-setup.exe`；升级冒烟还需要一份上一版安装包（`--previous`）。

### 发布产物（CI 保留上一版）

`.github/workflows/ci.yml` 有一个独立的 `package` job（`windows-latest`、Python 3.12，与 `test` 矩阵并行、不互相阻塞）：

1. `choco install innosetup` 安装 Inno Setup，找不到 `ISCC.exe` 时 job 直接失败并报错，不会伪装成功；
2. 跑 `packaging/build.ps1 -SkipTests`（测试已由 `test` job 覆盖），构建安装包；
3. 用 `actions/upload-artifact` 上传 `dist/installer/*.exe`，artifact 名为 `dupfind-installer-<版本>`（保留 90 天）；
4. 从最新 GitHub Release 下载上一版安装包（跳过与当前版本相同的 tag），执行
   `smoke_packaged.py <新包> --previous <旧包>` 验证升级保留用户数据。

**没有可用旧包时**（仓库还没有 Release，或只有当前版本），CI 会打印一条 `::notice` 说明「升级冒烟跳过、本次只做全新安装冒烟」，而不是静默通过。要真正启用升级验证，先发布一个旧版本 Release，CI 会自动取用。

`dist/` 被 `.gitignore` 忽略，产物只走 artifact，不提交。

`--keep` 保留临时安装目录便于排查。`build.ps1` 的 `-SkipTests` 跳过测试，`-SkipSmoke` 跳过安装冒烟。

几个打包决定：

- **onedir 而非 onefile**：onefile 每次启动都要解压到 `%TEMP%`，慢 2–5 秒且更易被误报。
- **装到 `%LOCALAPPDATA%\Programs\dupfind`**：`PrivilegesRequired=lowest`，标准用户不弹 UAC 就能安装与升级。
- **安装包同时带 `dupfind.exe` 和 `dupfind-cli.exe`**：前者双击启动 Web 界面，后者供高级用户与旧隔离区认领。
- **卸载默认保留 `%LOCALAPPDATA%\dupfind`**，会单独询问是否删除报告与隔离区记录；PATH 中的安装目录条目会被精确摘除。
- **不做代码签名**：首次安装会被 SmartScreen 提示「更多信息 → 仍要运行」。

发布前门禁与人工检查项见 [docs/release-gate.md](docs/release-gate.md)。

## 测试与质量门禁

固定命令（在仓库根执行）：

```powershell
.venv\Scripts\python.exe -m pytest -q --basetemp=F:\dupfind-pytest-tmp
.venv\Scripts\python.exe -m ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
.venv\Scripts\python.exe -m mypy dupfind
```

`--basetemp` 必须指到仓库所在盘（例如 `F:\dupfind-pytest-tmp`），不要用 `%LOCALAPPDATA%\Temp`：测试临时目录位于软保护路径下时会被 M6 程序数据规则误判。跑完可以删除这个临时目录。

当前收集到 **1029 条用例**（2026-12-01 合入基准目录、单文件操作、报告历史、状态手工兜底四个分支后 `pytest --collect-only` 实测，39 个 `test_*.py`；数量会随用例增加变化，以命令输出为准）。全量执行 **1028 passed + 1 skipped**：默认 basetemp 下 `tests/test_web_report_history.py::test_delete_rejects_symlink_file` 因本机未开启符号链接权限而 skip，其余全绿。测试构成：

- `tests/test_*_acceptance.py` — 黑盒调用 CLI 的验收用例；
- `tests/test_p0_regressions.py`、`tests/test_restore.py` 等 — 单元级回归；
- `tests/test_contracts.py` — 冻结 v0.2 契约（五类对象、错误码、24h 时效、摘要算法）；
- `tests/test_negative_*.py` — 负向用例：每条断言具体错误码，覆盖跨报告、报告变化、越界路径、假 manifest、只读/占用、截断、并发锁、Host/Origin、清空指纹等；
- Web 测试统一走 `tests/web_fixtures.py` 的 `make_web_client`，它固定 `base_url` 与 `X-Dupfind-Client`，否则会被门禁挡掉。

CI 见 `.github/workflows/ci.yml`：Windows + 3.11/3.12/3.13 矩阵，先跑 ruff 固定规则、再跑 `mypy dupfind`，最后 pytest；另有一个独立的 `package` job 并行构建安装包并上传 artifact，见下文「发布产物」。

提交前钩子见 `.pre-commit-config.yaml`（ruff `--fix` + `mypy dupfind`）。钩子用 `language: python` 自建隔离环境，ruff 与 mypy 都固定了版本，与 CI 和 dev extras 一致。装好 dev extras 后执行一次 `pre-commit install` 即可。

mypy 基线、启用的严格项与后续收紧路径见 [docs/mypy-baseline.md](docs/mypy-baseline.md)。

配套文档：

- [docs/contracts-v0.2.md](docs/contracts-v0.2.md) — 第 0 批冻结的共享契约（错误码、指纹、令牌、路径规则）
- [docs/manual-matrix.md](docs/manual-matrix.md) — Windows 手工验证矩阵：标准用户、硬链接、junction、长路径、只读、被占用、可移动盘、无权限目录
- [docs/release-gate.md](docs/release-gate.md) — 安装包发布门禁记录与人工检查清单
- [docs/mypy-baseline.md](docs/mypy-baseline.md) — mypy 基线（0 错误）与逐步收紧路径
- [docs/test-migration.md](docs/test-migration.md) — 测试基座迁移审计与测试卫生待办（§6.2 的 P1–P3）
- [docs/perf-report-loading.md](docs/perf-report-loading.md) — 大报告加载性能：方案 A（目录级判定缓存）已实施，B/C 待定

## 程序数据

安装版把可写数据放在 `%LOCALAPPDATA%\dupfind`，不写安装目录（`Program Files` 对标准用户只读）：

| 路径 | 内容 |
|---|---|
| `%LOCALAPPDATA%\Programs\dupfind\` | 程序安装目录（两个 exe） |
| `%LOCALAPPDATA%\dupfind\reports\` | Web/启动器默认的扫描报告目录（可用 `--report-dir` 覆盖） |
| `%LOCALAPPDATA%\dupfind\trash\<盘符>\` | 盘符根不可写时的隔离区同盘回退位置 |
| `%LOCALAPPDATA%\dupfind\` | 用户数据根；卸载时询问是否删除 |

以下文件位于进程工作目录（源码运行时就是仓库根）：

| 路径 | 内容 |
|---|---|
| `.dupfind-cache` | 哈希缓存（path + size + mtime；`--no-cache` 可禁用） |
| `dupfind-ignore.json` | 目录忽略清单 |
| `dupfind.toml` | 可选配置文件 |

隔离区默认仍是 `<盘符>:\_dupfind_trash`；盘符根不可写（标准用户扫 C 盘）时改用 `<扫描根>\_dupfind_trash`，两者都不行才落到 `%LOCALAPPDATA%\dupfind\trash\<盘符>`。这三者都要求与扫描根同盘；跨卷隔离区一律拒绝。

## 已知限制（v0.2）

- **仅 Windows、仅单盘** — 不支持跨卷处置，扫描一次只针对一个根目录；Web 盘符列表不列网络盘，云盘/网络驱动器不在支持范围。
- **无缩略图** — v0.2 结果页只显示类型标签与文件路径，没有缩略图或灯箱；文件行提供「打开所在文件夹」定位（`explorer /select`）。缩略图放到 v0.2.1。
- **无 CSV 导出、无复制清单** — 清理清单只能逐项勾选/移出；CSV 与复制文本放到 v0.2.1。
- **保护只读不放行** — 硬保护永远不放行；软保护只能在 `dupfind.toml` 的 `[protect]` 里追加/豁免，Web 没有开关。结果页会标出受保护组并禁用勾选，但不会提供「强制移动」入口。
- **隔离区中心同时显示两个口径** — 「隔离区全量」按文件系统枚举（清空删除的就是这些文件）与「本结果可还原」按记录核对（跨隔离区合计），两个数字不能互相替代。清空会连同未登记文件与其他结果批次一起删除，弹窗会明确提示。跨多个隔离区的同一组需用 CLI 分别还原。
- **大报告加载较慢** — 报告整体加载到浏览器，只有组卡分页（每页 20 组 + 加载更多），尚无服务端分页。视图构建已按目录缓存保护/隔离区判定（见 `docs/perf-report-loading.md` 方案 A），但首屏 payload 仍是大头。
- **Web 没有账号鉴权** — 靠 Host/Origin/自定义头门禁 + 只监听 `127.0.0.1` 保护；不要用 `--host 0.0.0.0` 暴露到局域网。
- **未做代码签名** — 安装包与 exe 均未签名，首次运行会被 SmartScreen 拦截，需要手动「仍要运行」。
- **冲突后缀绑定处置记录** — 早期版本还原只校验 `dst` 是 `<trash>\<盘符>\<相对路径>` 的镜像形状，`.dupfind-N` 后缀允许任意数字，隔离区里真实存在的 `a.dupfind-1.txt` 会被一份声称还原 `a.txt` 的 manifest 认领。现在处置时 manifest 每个动作额外记录 `dstBase`（无后缀镜像目标）与 `conflictIndex`（0 表示无冲突），还原按记录**精确重建**期望 `dst` 并逐字比较：序号或 base 对不上一律拒绝，「记录说序号 2、文件却是序号 1」这类错位认领不再成立。不含这两个字段的旧 manifest 仍走原来的形状校验（旧批次可照常还原，旧格式的上述风险保持不变）；只写了其中一个的半新记录按伪造处理、拒绝还原。**这不等于不可伪造**：记录本身若被按目标文件的真实序号改写，重建出的路径与实际文件一致，校验会通过。与所有 manifest 校验一样，这层保护以 manifest 内容可信为前提——`docs/contracts-v0.2.md` §4.3 已声明 manifest 内容不在防篡改边界内。

## 许可

[MIT](LICENSE)
