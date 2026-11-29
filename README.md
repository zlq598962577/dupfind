# dupfind

Windows 单盘重复文件查找与清理工具。先看清楚，再动手。

它不会一上来就全盘哈希。先用「同大小 + 文件名包含关系」筛出可疑副本，再对这批候选做头尾采样和全量哈希确认，最后把确认重复的文件**移入隔离区**而不是直接删除——随时可以还原。

```
遍历 → 排除过滤 → 按 size 分桶 → 文件名词元包含判定 → 头尾采样 → 全量哈希 → 确认分组
```

## 为什么这样设计

磁盘里的重复文件，绝大多数是「另存为」「复制备份」「微信/QQ 自动重命名」的产物，它们有个共同特征：**大小完全一致，文件名之间存在包含关系**（`报告.pdf` / `报告-副本.pdf`）。利用这一点，可以把需要哈希的文件从几十万个降到几百个。

三条原则贯穿始终：

1. **扫描只读、处置可撤销** — 扫描不修改任何文件；处置先把副本移入隔离区，随时可还原
2. **误报优先于漏报** — 宁可少报，不可误删
3. **过程透明** — 跳过、拒绝访问、疑似、确认，全部计数并可见

## 安装

**普通用户**：下载 `dupfind-<版本>-setup.exe` 双击安装。装到 `%LOCALAPPDATA%\Programs\dupfind`，不需要管理员权限，也不需要预装 Python。

**从源码**：需要 Python 3.11+，仅支持 Windows。

```powershell
pip install -e .
```

可选依赖：

```powershell
pip install -e ".[blake3,web]"
```

- `blake3` — 更快的哈希算法（缺失时自动退回 SHA-256）
- `web` — 本地可视化界面
- `dev` — 测试与静态检查（pytest、httpx2、固定版本的 ruff）

## 快速开始

```powershell
dupfind scan E:\ --out report.json
```

看摘要，确认没问题后先 dry-run 一遍：

```powershell
dupfind apply report.json --trash E:\_dupfind_trash --keep shortest --yes
```

确认输出符合预期，再去掉 dry-run：

```powershell
dupfind apply report.json --trash E:\_dupfind_trash --keep shortest --yes --no-dry-run
```

想反悔：

```powershell
dupfind restore E:\_dupfind_trash --no-dry-run
```

确认不再需要，真正释放空间：

```powershell
dupfind empty E:\_dupfind_trash --no-dry-run
```

## 命令

### `scan <root>`

扫描单个卷，产出 JSON 报告。只读。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--out` | `dupfind-report.json` | 报告输出路径 |
| `--min-size` | `1KB` | 小于该大小不参与（`0` 表示不限） |
| `--max-depth` | 不限 | 递归深度 |
| `--exclude-add` | 无 | 追加排除 glob，可多次 |
| `--no-exclude` | false | 关闭全部排除规则 |
| `--show-excluded` | false | 逐条打印被跳过的路径 |
| `--exclude-dry-run` | false | 只展示将被跳过的内容，不执行扫描 |
| `--sample-size` | `4KB` | 头尾采样大小 |
| `--no-hash` | false | 只做名字+大小筛选，结论为 `suspect` |
| `--content-only` | false | 忽略名字规则，所有同大小文件进入哈希 |
| `--threads` | 4 | 哈希并发数 |
| `--cache` / `--no-cache` | `.dupfind-cache` | 哈希缓存（path+size+mtime） |
| `--json` | false | 只输出 JSON 摘要到 stdout |
| `--config` | 工作目录 `dupfind.toml` | 配置文件路径 |

### `apply <report>`

基于报告批量处置。**默认 dry-run**。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--trash` | `<盘符>:\_dupfind_trash` | 隔离区目录 |
| `--keep` | `ask` | `shortest` / `newest` / `ask` |
| `--dry-run` | **true** | 只打印计划动作 |
| `--yes` | false | 跳过逐页确认 |
| `--page` | 10 | 每页分组数 |
| `--min-savings` | `0` | 只处理可节省空间达阈值的组 |
| `--no-verify-content` | false | 跳过移动前的头尾采样复核 |

交互模式下按页展示，输入单字符指令：`k` 本页全部处理 / `s` 本页跳过 / `1-9` 逐组选择 / `a` 全部剩余 / `p` 上一页 / `q` 退出。

### `restore <manifest|目录>`

把隔离区里的文件还原到原位置。传目录时处理其中全部 manifest。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--dry-run` | true | 只打印计划动作 |
| `--on-conflict` | `skip` | 原位置已有文件时：`skip` / `rename` / `overwrite` |
| `--report` | 无 | 只还原 `report` 字段指向该报告（绝对路径）的 manifest；不指定时还原整个隔离区 |

还原是幂等的，重复执行不会出错。apply 期间每个动作先写 journal 再移动，所以即使进程被强杀，也能从 journal 完整还原——包括「移动已完成、状态还停在 pending」这种最窄的时间窗口。传目录时也会一并发现只有 journal、快照尚未落盘的 manifest。

还原前会校验 manifest 里的 `dst` 必须与 `src` 构成隔离区的镜像路径（`<trash>\<盘符>\<相对路径>`，允许 `.dupfind-N` 冲突后缀），伪造 manifest 不能借还原搬走其他批次的文件。

`--report` 只匹配绝对路径；更早版本写入的相对 `report` 无法可靠归属，这类旧批次仍可用整区还原。Web 端按组还原时还会核对 manifest 动作的 `src` 是否属于当前报告的该组，防止报告重扫后组号错位。

### `empty <trash>`

清空隔离区，真正释放磁盘空间。

| 参数 | 默认 | 说明 |
|---|---|---|
| `--dry-run` | true | 只列出将删除的文件 |
| `--purge-manifests` | false | 连 manifest 一并删除（默认保留便于追溯） |
| `--yes` | false | 跳过 `DELETE` 确认 |

拒绝清空盘符根目录与系统目录；目录里没有 `manifest-*.json` 时也拒绝——那不是隔离区，多半是路径写错了。payload 删除失败时会保留全部 manifest，那些文件还能靠它还原。

## 报告格式

```json
{
  "version": 1,
  "scan": {
    "root": "E:\\",
    "startedAt": "2026-11-06T10:00:00+08:00",
    "durationMs": 227136,
    "filesScanned": 208075,
    "excludedDirs": 72,
    "excludedFiles": 25064,
    "accessDenied": 0,
    "errors": 0,
    "partial": false,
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
          "path": "E:\\docs\\supermap.zip",
          "normalizedName": "supermap-idesktop-11.0.2-win64-bin",
          "mtime": "2023-11-01T17:13:30+08:00",
          "fileId": "0xD4A3662C000600000001D9D9",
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

### 覆盖账（`scan.coverage`）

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

### 生效参数（`scan.options`）

可选字段，同样不递增报告版本。它记录「这份结果是怎么来的」，用户看到漏检时不必猜：

```json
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
  "toolVersion": "0.1.0",
  "configSource": null,
  "protection": {
    "schemaVersion": 1,
    "enabled": true,
    "policySha256": "…",
    "builtinVersion": 1
  }
}
```

`mode` 是引擎实际执行的口径：`name`（名字筛候选 + 全量内容比对）、`content`（忽略名字规则，所有同大小文件比对）、`no_hash`（只做名字+大小）。`protection` 是本次扫描生效的保护策略版本，处置时用它比对「保护范围是否变了」。

### 跳过明细（`scan.exclusions`）

可选字段：按**稳定分类码**聚合的排除命中，前端据此给一句人话。

```json
"exclusions": [
  {"code": "system_dir", "label": "系统目录", "kind": "dir", "dirs": 2, "files": 0, "filesKnown": false},
  {"code": "extension", "label": "扩展名黑名单", "kind": "file", "dirs": 0, "files": 25064, "filesKnown": true}
]
```

`kind=dir` 的条目没有枚举子树，文件数**不可知**，因此 `filesKnown=false`，界面显示「另有未知数量」而不是 0。分类码：`system_dir`、`dir_name`、`glob`、`ignore_dir`、`hidden_system`、`extension`、`root_file`、`reparse_point`、`too_small`、`max_depth`、`protected_skip`（默认不扫描的临时目录）。

## 排除规则

三层，均可配置：

1. **目录黑名单** — `<盘符>:\Windows`、`Program Files`、`ProgramData`、`$Recycle.Bin` 等；任意层级的 `.git`、`node_modules`、`.venv`、`__pycache__`、`_dupfind_trash` 等
2. **文件级过滤** — `.dll .exe .sys .msi .cab .mui .pdb .tmp .log .etl .dmp`；隐藏+系统属性同时具备的文件；`pagefile.sys` 等系统根文件
3. **用户自定义** — `dupfind.toml` 或 `--exclude-add <glob>`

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
```

## 安全机制

**扫描阶段**不写任何文件。**处置阶段**有以下保护：

1. **隔离而非删除** — 文件按 `<trash>/<盘符>/<相对路径>` 镜像存放，manifest 记录每个动作。隔离区本身被默认排除规则跳过，且**隔离区里的副本永不被选作保留项**——否则「活文件被移进隔离区、保留项又在隔离区」，随后 `empty` 会把唯一的数据删光
2. **系统目录保护** — `C:\Windows`、`Program Files`、`ProgramData` 及系统根文件永不移动，优先级高于 `--keep` 策略
3. **内容复核** — 移动前对「待删 vs 保留」各做一次头尾 4KB 采样比对，挡住扫描后被改动的情况
4. **路径校验** — 拒绝 `..` 逃逸、非本地绝对路径，以及 dst 落在 trash 之外、或 src 指向系统目录的伪造 manifest；trash 根目录一律由 manifest 文件的实际位置推导，不采信文件里声明的值
5. **不跟随链接** — `empty` 既不跟随也不删除隔离区内的符号链接/junction（包括清理空目录时），避免删到隔离区之外
6. **清空保护** — `empty` 拒绝清空盘符根目录、系统目录、junction，以及根目录下没有 dupfind manifest 的普通目录；实际执行要求输入 `DELETE`
7. **隔离区身份标记** — dupfind 新建隔离区时写 `.dupfind-trash.json`；`empty` 只接受带标记、或自指 manifest/journal 能证明身份的目录。给已有目录补标记等于把它「祝福」成可被清空的区域，因此 `ensure()` 拒绝把含用户资料的目录当隔离区
8. **还原绝不覆盖** — 非覆盖模式先 `os.rename`，失败再走不带 `REPLACE_EXISTING` 的 `MoveFileExW`；只有显式 `--on-conflict overwrite`（仅 CLI）才会覆盖
9. **实际释放口径** — 清空时按物理文件（`VolumeSerialNumber + FileId`）聚合，只有组内所有硬链接都被删除才计入「实际释放」；有外部链接时单独列出，不虚报
10. **报告 24 小时时效** — Web 清理入口要求报告在 `[startedAt, startedAt+86400)` 内；过期或时间不可确认的报告只允许查看与还原
11. **本地 API 门禁** — Web 只接受 loopback Host，跨站 Origin 与非浏览器客户端（缺 `X-Dupfind-Client`）的写请求一律 403，挡住 DNS rebinding

系统目录的判定基于**规约后的真实路径**，因此下列写法同样会被识别并拦截：

| 写法 | 说明 |
|---|---|
| `C:\WINDOWS` | 大小写不敏感 |
| `C:\Windows ` | 尾随空格，系统会静默剥掉 |
| `C:\Windows.` | 尾随点，同上 |
| `C:\PROGRA~1` | 8.3 短名，指向 `Program Files` |
| `\\?\C:\Windows` | 扩展长度前缀 |

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功，且存在确认重复 / 有文件被处理 |
| 1 | 成功，未发现重复 / 没有可处理的动作 |
| 2 | 参数错误、运行失败 |
| 3 | 报告文件格式/版本不匹配 |
| 130 | 用户中断（已保存部分结果） |

## 硬链接与可节省空间

同一物理文件通过硬链接出现在多个路径时，只占一份磁盘空间。工具用 `VolumeSerialNumber + FileId` 识别它们：

- 整组都是同一物理文件 → `status=shared`，`savingsBytes=0`
- 混合场景（1 个独立副本 + 若干互为硬链接的文件）→ 按**物理簇**计算，保留一簇、移走其余簇，可节省空间按实际占用计算

硬链接簇要么整簇保留、要么整簇移走，不会只移动其中一部分。

## Web 界面

```powershell
dupfind-web --port 8123
```

安装包里也可以直接双击启动器（`dupfind-app`），它会复用已在运行的实例并打开浏览器。

打开 http://127.0.0.1:8123 ，界面上可以完成完整的处置闭环：

1. **扫描** 选定盘符，或加载已有报告 JSON；
2. **勾选** 要处置的确认组（硬链接组、疑似组、受保护路径不可勾选）；
3. **预览** 看清按目录、按扩展名的聚合结果，以及将移动多少文件、释放多少空间；
4. **执行** 把副本移入 `<盘符>:\_dupfind_trash`；
5. **还原** 或 **清空隔离区** —— 只有清空才真正释放磁盘空间，清空前必须在弹窗里勾选确认。

还原入口有三处，作用范围都是「当前报告」，不会动隔离区里其他报告的批次：

- 已处置 / 部分处置组卡片上的 **还原此组**：只还原这一组（含该组更早批次）；
- 状态横幅上的 **还原本报告已处置…**：批量撤销本报告的全部处置；
- 处置进度框里的 **还原本次处置**：撤销刚完成的这一次任务涉及的组。

每次还原都会先弹预览（组数、文件数、字节、隔离区路径、缺失/已在原处/冲突数量），完成后自动刷新处置状态。无 `report` 字段或相对路径的旧 manifest、以及分布在多个隔离区的组，Web 会明确提示改用 CLI 还原。

处置规则与 CLI 完全一致（同一套 `build_plan` / `execute_plan`）：受保护路径不动、隔离区里的副本不会被选为保留项、移动前复核文件大小与头尾内容、超过 20 个文件或 1 GiB 需要二次确认。Web 界面与 CLI 都只监听本机，处置与还原全部在本地完成。

顶栏的 **退出** 按钮会关闭本地服务（`POST /api/quit`）；只接受本机请求。

### 本地 API 门禁

Web 服务对写操作（`POST`/`PUT`/`PATCH`/`DELETE`）要求：

- `Host` 是 loopback 主机名（按 `--host` 实际监听地址放行），挡住 DNS rebinding；
- `Origin` 缺失或是 loopback，挡住跨站请求；
- 带 `X-Dupfind-Client: web` 请求头。这是非简单头，跨站请求必须先过 CORS 预检，而本服务不返回 CORS 头，所以预检必然失败。

`GET` 只校验 Host，不要求自定义头。

## 开发

```powershell
python -m pytest
ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
```

测试分三类：`tests/test_*_acceptance.py` 是规格第 10 节的验收用例（黑盒调用 CLI）；`tests/test_p0_regressions.py`、`tests/test_restore.py` 是单元级回归；`tests/test_contracts.py` 冻结 v0.2 契约（五类对象、错误码、24h 时效、摘要算法）。Web 测试统一走 `tests/web_fixtures.py` 的 `make_web_client`，它固定 `base_url` 与 `X-Dupfind-Client`，否则会被门禁挡掉。

CI 见 `.github/workflows/ci.yml`：Windows + 3.11/3.12/3.13 矩阵。

## 程序数据

安装包运行时，报告、缓存、日志与隔离区回退目录都在 `%LOCALAPPDATA%\dupfind`：

| 路径 | 内容 |
|---|---|
| `reports\` | 扫描报告 |
| `cache.json` | 哈希缓存 |
| `logs\` | 日志 |
| `trash\<盘符>\` | 盘符根不可写时的隔离区回退位置 |

隔离区默认仍是 `<盘符>:\_dupfind_trash`；盘符根不可写（标准用户扫 C 盘）时改用 `<扫描根>\_dupfind_trash`，两者都不行才落到 `%LOCALAPPDATA%\dupfind\trash\<盘符>`。跨卷隔离区一律拒绝。

## 打包安装包

需要 PyInstaller 与 Inno Setup 6（两者都免费，含商业用途）：

```powershell
winget install JRSoftware.InnoSetup
uv pip install --python .venv\Scripts\python.exe pyinstaller
```

然后一条命令出安装包：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -Version 0.1.0
```

流程：测试 + ruff → PyInstaller（onedir）→ CLI 冒烟 → Inno Setup 编译 → 静默安装/运行/卸载冒烟。产物在 `dist\installer\dupfind-<版本>-setup.exe`（约 23 MB）。

几个打包决定：

- **onedir 而非 onefile**：onefile 每次启动都要解压到 `%TEMP%`，慢 2–5 秒且更易被误报。
- **装到 `%LOCALAPPDATA%\Programs\dupfind`**：`PrivilegesRequired=lowest`，标准用户不弹 UAC 就能安装与升级。
- **安装包同时带 `dupfind.exe` 和 `dupfind-cli.exe`**：前者双击启动 Web 界面，后者供高级用户与旧隔离区认领。
- **卸载默认保留 `%LOCALAPPDATA%\dupfind`**，会单独询问是否删除报告与隔离区记录。
- **不做代码签名**：首次安装会被 SmartScreen 提示「更多信息 → 仍要运行」。

`-SkipTests` 跳过测试，`-SkipSmoke` 跳过安装冒烟。

## 已知限制

- 仅支持 Windows，仅扫描单个卷，不跨盘
- 不提供真删除（只能隔离后清空）
- 不支持云盘/网络驱动器
- 大报告（数万组）在 Web 界面加载较慢，尚未分页
- Web 还原一次只处理一个隔离区；同一组的文件分散在多个隔离区时需用 CLI 分别还原
- Web 界面没有账号鉴权，靠 Host/Origin/自定义头门禁 + 只监听 `127.0.0.1` 保护；不要用 `--host 0.0.0.0` 暴露到局域网
- 安装包未做代码签名，首次运行会被 SmartScreen 拦截，需要手动「仍要运行」

## 许可

[MIT](LICENSE)
