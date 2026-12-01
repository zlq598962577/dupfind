# dupfind v0.2 Windows 手工验收矩阵

> 依据：`F:\AIWORKSPACE\work\dupfind_md\PLAN-V0.2.md` §6「验收要点」、`docs/contracts-v0.2.md`、`docs/release-gate.md`。
>
> 本文是**待执行**的验收矩阵，不是验收通过记录。§0.2 的自动化基线已在当前 worktree 实际运行并记录；J1–J8、W1–W8、U1–U5、P1–P8 的手工步骤需要在目标 Windows 机器上逐项执行并签字。
>
> 本文只描述验收方法与当前实现观察，不修改任何产品行为。当前实现与 PLAN 的差距集中在 §5「已知差距与开放项」；差距未关闭前，对应验收项不得判通过。

---

## 0. 执行说明

### 0.1 环境、数据与启动方式

**机器与账户**

- Windows 10/11 x64，NTFS；被测卷至少有 2 GiB 空闲空间。
- 使用**标准用户**（非管理员）会话；UAC 保持默认。只有安装包门禁 P1 明确要求验证“无管理员”。
- 浏览器使用当前 Edge 或 Chrome；不要用 IE。
- 不关闭 Windows Defender 的实时保护来“让测试通过”；如果实时保护导致文件被占用，按 W6 记录为被占用场景。

**测试数据**

- 统一使用测试根，例如 `D:\dupfind-lab`。不要用真实照片、文档、代码仓库或 `%USERPROFILE%` 做移动/清空测试。
- 需要“破坏性”的步骤一律使用复制出来的测试文件；执行前记录文件列表与哈希，执行后逐项对照。
- 需要构造“敏感路径”时，优先在测试根下创建名为 `AppData`、`ProgramData` 或 `Program Files` 的子目录；保护判定按路径段名生效（见 `dupfind/protection.py` 的 `PROGRAM_DATA_DIR_NAMES`），这样可以在不碰真实系统目录的前提下覆盖规则。真实 `%LOCALAPPDATA%` 分支另见 J7 与 D3。

**源码方式启动 Web**

```powershell
cd F:\AIWORKSPACE\work\dupfind
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.web --port 8123 --report-dir D:\dupfind-lab\reports
```

- 端口 8123 被占用时会自动改用 8124–8142 中第一个可用端口；以控制台打印的 `http://127.0.0.1:<port>` 为准。
- `--report-dir` 指向测试报告目录，便于 J6 放损坏/partial 报告。省略时报告目录是 `%LOCALAPPDATA%\dupfind\reports`；源码运行在无法创建该目录时才退回工作目录的 `dupfind-reports`。

**安装包方式启动**

- 安装后双击 `%LOCALAPPDATA%\Programs\dupfind\dupfind.exe`；命令行使用 `%LOCALAPPDATA%\Programs\dupfind\dupfind-cli.exe`。
- 安装包版本以 `pyproject.toml` 的 `0.2.0` 为准；最终发布产物是 `dist\installer\dupfind-0.2.0-setup.exe`。仓库里 `dist\` 被 `.gitignore` 忽略，当前主工作区只有一份 `dupfind-0.1.0-setup.exe`（`0.1.1` 已不在），**0.2.0 安装包需要先用 `packaging\build.ps1` 重建**；升级冒烟还需要上一版安装包（`--previous`），当前只能拿 0.1.0 充当。

**常用 CLI（用于制造测试数据或对照）**

```powershell
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli scan D:\dupfind-lab\j2 --out D:\dupfind-lab\reports\j2.json
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli scan D:\dupfind-lab\j2 --out D:\dupfind-lab\reports\j2-fast.json --fast
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli scan D:\dupfind-lab\j2 --out D:\dupfind-lab\reports\j2-nohash.json --no-hash
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli apply D:\dupfind-lab\reports\j2.json --dry-run
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli restore D:\dupfind-lab\_dupfind_trash --dry-run --on-conflict skip
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli empty D:\dupfind-lab\_dupfind_trash --dry-run
```

- `apply`、`restore`、`empty` 默认都是 `--dry-run`；真正执行分别需要 `--no-dry-run`，其中 `empty --no-dry-run` 没有 `--yes` 时会要求输入 `DELETE`。
- CLI 的 `apply`/`restore`/`empty` 与 Web 共用同一把跨进程隔离区锁；不要同时开两个处置任务。

### 0.2 自动化基线（本 worktree 已运行）

**全量 pytest**

```powershell
cd F:\AIWORKSPACE\work\dupfind
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m pytest -q --basetemp=F:\AIWORKSPACE\work\dupfind\.pytest-tmp-manual
```

2026-11-30 在 `master`（`ad7be0c`）上 `pytest --collect-only -q` 实测收集 **926** 条（34 个 `test_*.py`）；2026-12-01 CLI 默认改为按内容核对、补上 `--no-hash` 与硬链接的回归用例、并合入隔离区冲突序号校验分支后为 **949** 条（36 个 `test_*.py`）；再补上「恢复为待处理」的 10 条回归后为 **959** 条；最后合入基准目录、单文件操作、报告历史三个功能分支后为 **1029** 条（39 个 `test_*.py`）。用例数会随开发变化，以命令输出为准。

```text
1029 tests collected in 1.41s
```

- 收集总数：**1029**（`pytest --collect-only -q`；39 个 `test_*.py`）。
- 若把 basetemp 指到未启用 8.3 短名的卷（例如 `build.ps1` 的 `.pytest-tmp-build`），`tests/test_web_disposal.py::test_trash_lock_canonicalizes_short_names` 会 skip；本机未开启符号链接权限时 `tests/test_web_report_history.py::test_delete_rejects_symlink_file` 也会 skip，全量表现为 **1028 passed + 1 skipped**；两者都是全绿。
- 曾经的 3 条 strict xfail（D9：无效盘符隔离区 500、restore 跨盘、restore 忽略请求 groupIds）已在本批修复并转成正常回归用例，全量结果里不再有 xfailed。
- 因此本次基线记录为“**925 passed + 1 skipped**（默认 basetemp，`ad7be0c`）”；在未启用短名的卷上 925 passed + 1 skipped 即全绿。修复记录与三条回归用例见 D9。当前基线已推进到 **1029 条**（2026-12-01 合入四个功能分支后实测，见 README 测试基线）。

**负向用例**

四个负向文件共收集 **132** 条（超过 PLAN 要求的 ≥100）：

| 文件 | 收集条数 |
|---|---:|
| `tests/test_negative_apply.py` | 34 |
| `tests/test_negative_gate_api.py` | 34 |
| `tests/test_negative_restore.py` | 32 |
| `tests/test_negative_trash.py` | 32 |

**Web 测试基座**

- `tests/web_fixtures.py` 固定 `base_url="http://127.0.0.1:8123"`，写请求统一带 `X-Dupfind-Client: web` 头；这与服务端的 Host/Origin/客户端头门禁一致。
- 这不替代真实浏览器手工验收：自动化只证明 API 契约与后端行为，不证明按钮、文案、键盘焦点和刷新后的页面状态。

**静态检查**

```powershell
F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
```

**PLAN §6 自动化条目的边界**

- PLAN 提到的“原 273 个测试全绿”是历史基线；当前仓库测试已扩充到 1029 条。本轮按当前 1029 条全量运行，没有单独筛出历史 273 条子集；如果发布门禁要求逐条证明那 273 条，需要在对应的基线提交上另跑一次并单独归档。
- 本矩阵按当前收集与运行结果记录，不把历史 273 条与新增用例混写成一个“全部通过”的数字。
- PLAN 提到的 CSV 注入与缩略图 415/413 属 v0.2.1 范围；当前 v0.2 源码没有 CSV 导出，也没有缩略图端点，故不纳入本矩阵，也不伪造对应测试。
- 真机上的硬链接、junction、可移动盘、无权限目录、断网与 SmartScreen 仍需人工；对应自动化只能作为辅助证据。

### 0.3 判定规则

每一项都必须同时具备四个要素：**前置条件、操作步骤、期望结果、判定标准**。本文件每一项的“判定标准”都给出可观察的通过/不通过条件。

| 判定 | 含义 |
|---|---|
| 通过（PASS） | 所有期望结果都满足，证据可复查；涉及文件的步骤有执行前后清单或截图。 |
| 不通过（FAIL） | 任一期望结果不满足，或出现数据丢失、错误文件被移动、界面与执行数字不一致。 |
| 跳过（SKIP） | 环境无法构造（例如标准用户无法创建 junction、无法造系统目录文件）。必须写明原因与替代的自动化证据；**跳过不等于通过**。 |
| 阻塞（BLOCKED） | 缺少安装包、旧版本包、可移动盘等前置条件，未能开始执行；不得记为通过。 |

**自动化覆盖的写法**

- “已由 `tests/xxx.py` 覆盖”只表示该测试文件中的指定用例覆盖了对应的**后端/契约**行为。
- 界面按钮、页面跳转、刷新后的入口、键盘焦点、文案是否可理解，仍标“需人工执行”。
- 若某项完全没有自动化，明写“无自动化覆盖，需人工执行”；不得用相邻测试冒充。

**证据建议**

- 截图：节点名称建议写 `J1-01-scan.png`、`J4-03-refresh.png`、`P4-02-install.png` 等。
- 命令行输出：保存报告路径、退出码、`--json` 摘要或 `pytest` 日志。
- 文件系统：`Get-FileHash` 前后值、`Get-ChildItem` 清单、隔离区 `.dupfind-trash.json` 与 manifest 路径。
- 网络：P3 记录 `Get-NetTCPConnection` 只出现 `127.0.0.1` 的回环连接。

### 0.4 与 `docs/release-gate.md` 的关系

- 本文的 P1–P8 与 `docs/release-gate.md` 的 #1–#8 一一对应：P1 标准用户、P2 无 Python、P3 断网、P4 安装、P5 升级、P6 卸载、P7 单实例、P8 SmartScreen。
- `docs/release-gate.md` 已记录的构建、静默安装/卸载冒烟与人工 M1–M6 仍是发布证据；本文件补充的是**普通用户旅程**与**结果页/处置前核对**的手工步骤。
- `packaging/build.ps1` 与 `packaging/smoke_packaged.py` 是发布门禁脚本，不是 pytest 用例。引用时必须写“已由 `packaging/smoke_packaged.py` 覆盖（发布门禁脚本）”，不能写成 `tests/` 覆盖。
- `dupfind/__init__.py`、`pyproject.toml`、`packaging/build.ps1`、`packaging/dupfind.iss` 已统一为 `0.2.0`，最终构建与升级冒烟结果见 `docs/release-gate.md`。执行 P4/P5 前以实际构建版本为准。

---

## 1. 普通用户旅程 J1–J8

### J1 不输入路径，从快捷入口选文件夹 → 扫描 → 看到结果

**对应**：PLAN §6-1。

**前置条件**

- Web 已在标准用户下启动，浏览器打开的是 `http://127.0.0.1:<port>`。
- `D:\dupfind-lab\j1`（或测试盘）下准备 3–5 组重复照片/文档，单组 2–3 个副本，文件总大小小于 1 GiB。
- 浏览器为全新会话（无 `recentRoots` 也可以），或先清除站点本地存储以验证首次使用体验。

**操作步骤**

1. 打开「扫描」页，不点击手动输入框、不输入任何路径。
2. 观察「选择文件夹」区域：当前页面提供盘符快捷按钮（`quickRoots`）、「最近使用」和「或手动输入路径」。点击测试盘对应的盘符按钮。
3. 点击「浏览…」，确认面板首屏有「盘符」与「常用位置」（桌面/下载/文档/图片/视频/音乐），可逐层进入子目录并「选择此文件夹」。
4. 确认底部文件夹路径显示为所选盘符/目录后，点击「开始扫描」。
5. 等待进度完成，点击「查看结果」；确认概览出现组数、可清理空间与文件类型分布。

**期望结果**

- 不输入任何路径即可选中文件夹并完成扫描；扫描只读，不改动源文件。
- 结果页能看到概览、类型 chip、组卡片；概览数字与报告摘要一致。
- 按 PLAN §6-1，可从「浏览…」面板的「常用位置 → 图片」直接进入并选择文件夹（D1 已解决：浏览面板消费 `/api/browse` 的 volumes/places/directories）。

**判定标准**

- 通过：不输入路径即可完成“选文件夹 → 扫描 → 看到结果”，且 PLAN 要求的「图片」快捷入口可用。
- 不通过：必须手输路径；或只能选整盘、无法从「图片」快捷入口选目录；或扫描改动了源文件。
- D1 已解决（2026-11-30）：按 PLAN 的「图片/常用位置入口 + 目录浏览」判定；仍需人工确认浏览面板的实际体验（路径显示、跳过标注、键盘焦点）。

**自动化覆盖**

- 已由 `tests/test_m1_browse.py::test_browse_without_path_returns_volumes_and_places`、`test_browse_endpoint` 覆盖后端 `/api/browse` 的盘符与常用位置数据。
- 已由 `tests/test_web_disposal.py::test_volumes_lists_only_local_drives_quickly` 覆盖盘符列表接口。
- 已由 `tests/test_web_state.py::test_scan_task_exposes_coverage_when_finished` 覆盖 Web 扫描任务链路；已由 `tests/test_scan_acceptance.py::test_case_01_same_size_same_content_confirmed_with_savings` 覆盖 CLI 扫描确认组与收益计算。结果页渲染与页面跳转不在这些测试范围内。
- 浏览面板（`/api/browse` 的 places/directories）前端已接线，后端有上述测试；面板交互、路径回填与页面跳转：**需人工执行**。

---

### J2 改名副本：默认按内容核对找到；快速模式提示未比对；再按内容重扫找到

**对应**：PLAN §6-2。

**前置条件**

- 测试根 `D:\dupfind-lab\j2` 下准备：
  - `照片\img1.jpg` 与 `照片\img12.jpg`：内容完全相同，文件名不像；
  - 可选 `文档\合同.pdf` 与 `文档\合同-副本.pdf`：内容相同、名字相关。
- 所有测试文件大于默认最小大小（默认 1 KiB）；若使用空文件，会被“0 字节不分组”规则排除。

**操作步骤**

1. 打开扫描页，确认扫描方式默认选中「按内容核对」；选择 `D:\dupfind-lab\j2`，点击「开始扫描」。
2. 在结果中搜索 `img1`，展开组卡，确认 `img1.jpg` 与 `img12.jpg` 被列为同一确认组，证据文案为「内容相同（已逐字节比对）」。
3. 返回扫描页，选择同目录，切换为「只看文件名」（快速模式），再次扫描。
4. 在完成页查看覆盖账：记录「同大小的文件」「已完整核对」「未核对」三个数字；展开「跳过 / 未核对的原因」，找到「名字不像，未做内容比对」一行，记录数量。
5. 确认 `img1/img12` 在快速模式结果中不是“确认”组（可能是“疑似”或未成组），且页面没有把它们显示成可清理的确认重复。
6. 切回「按内容核对」，对同目录重新扫描，确认 `img1/img12` 再次出现。

**期望结果**

- 默认按内容核对能发现改名副本。
- 快速模式不做内容比对，覆盖账明确显示未核对数量和原因，不能把“名字不像”误报为“确认重复”。
- 切回按内容核对后能重新找到该组；不需要手工编辑报告。
- 扫描前后测试文件内容与数量不变。

**判定标准**

- 通过：步骤 2、4、6 全部满足；快速模式中的确认组不包含 `img1/img12`；覆盖账的“未核对”数量大于 0 且原因可读。
- 不通过：默认模式找不到改名副本；快速模式把它们标为确认；覆盖账没有“未核对/名字不像”信息；重扫仍找不到。
- 界面使用「未核对」聚合数字，明细行文案是「名字不像，未做内容比对」，不是 PLAN 原文的「同大小未比对 N」；这是文案差异，不单独判失败，但验收记录要写清实际看到的数字。

**自动化覆盖**

- 已由 `tests/test_scan_acceptance.py::test_case_04_img1_img12_found_by_default_and_fast_misses` 覆盖「默认按内容核对找到改名副本、`--fast` 不确认、`--content-only` 语义不变」。
- 已由 `tests/test_scan_acceptance.py::test_case_04b_fast_and_content_only_are_mutually_exclusive` 覆盖 `--fast` 与 `--content-only` 同时给出时的用法错误（退出码 2）。
- 已由 `tests/test_web_state.py::test_scan_payload_defaults_to_content_mode`、`test_scan_payload_explicit_fast_mode_keeps_name_filtering`、`test_meta_defaults_match_ui_thorough_mode` 覆盖 Web 后端默认值与 UI「按内容核对」一致、显式快速模式仍按名字规则。
- 已由 `tests/test_scan_acceptance.py::test_case_08_no_hash_reports_all_suspect` 覆盖 `--no-hash` 全部为 suspected。
- 已由 `tests/test_coverage.py::test_name_filtered_out`、`test_content_only_has_no_name_filtering`、`test_shared_hardlink_survives_content_mode_with_other_same_size`、`test_hash_skipped_with_no_hash`、`test_report_writes_and_reloads_coverage` 覆盖覆盖账分区、快速模式跳过原因、按内容核对时硬链接 shared 组与报告重载。
- 完成页覆盖账的视觉呈现与“从快速模式切回内容模式”的页面流程：**需人工执行**。

---

### J3 组卡看懂依据、逐组改选保留、加入清单 → 核对 → 执行

**对应**：PLAN §6-3；与 U1、U2 共用证据。

**前置条件**

- 一份新鲜的扫描报告（24 小时内），至少包含：
  - 1 个 2 副本确认组；
  - 1 个 3 副本确认组（便于看“保留 1 份、移走 2 份”）；
  - 组内文件总大小低于确认阈值（<20 文件、<1 GiB、<100 组），避免触发大额确认。
- 当前浏览器没有正在运行的扫描/处置任务。

**操作步骤**

1. 打开结果页，展开一个确认组。核对：
   - 折叠态标题是否说明“保留哪一份、移走几份、可释放多少”；
   - 展开后左右两栏是否为「将保留（N 个路径）」与「将移走」；
   - 判定依据是否为「内容相同（已逐字节比对）」；
   - 是否显示当前保留策略（「最短名称」/「最新修改」）和“按该策略保留：<路径>”。
2. 在顶部「保留策略」中由「最短名称」切到「最新修改」，观察组卡的保留路径、移走数量、可释放空间是否随之重算；再切回。
3. 按 PLAN 要求，尝试在**单个组内**改选另一份作为保留（查找组内单选/“保留这份”控件）。记录是否存在。
4. 通过组卡复选框或「本页 20 组」「当前筛选前 10 组」把至少 2 组加入清单；打开「查看清单」抽屉。
5. 在抽屉核对组数、保留份数、移走文件数、释放空间、隔离区路径；逐组核对保留路径。
6. 点击「预览并处置」，核对预览弹窗的组数、文件数、释放空间、隔离区、按目录/扩展名汇总、跳过原因；确认与抽屉顶部汇总一致。
7. 点击「移入隔离区」执行；在进度框等待完成；刷新结果页，确认所选组变为「已处置」，未选组不变。

**期望结果**

- 组卡能让人看懂“为什么是重复”，并明确保留谁、移走谁、释放多少。
- PLAN 要求每组可按物理簇单选“保留这份”：已在左右对照视图的每个簇上提供「保留这份」单选（见 D2），预览载荷按 `items[].keepPath` 发送。
- 清单抽屉与预览弹窗的组数/文件数/释放空间一致；执行后实际移动的文件与预览一致，保留文件仍在原处。
- 执行后结果是「已处置」，刷新后状态保持；没有受保护路径被移动。

**判定标准**

- 通过：步骤 1、2、4、5、6、7 全部满足，且 PLAN 要求的逐组改选可用；预览/执行/磁盘三方数字一致；保留文件未移动。
- 不通过：组卡无法解释依据；预览与执行数字不一致；移动了保留文件或受保护文件；刷新后状态丢失。
- 分项：逐组改选（D2）已补齐（2026-11-30），按 PLAN 口径不再因该项判不通过。
- 大额处置的确认交互见 U1 与 D6：当前超过阈值要求输入 `DELETE`，与 PLAN 的“勾选我已核对”不一致。

**自动化覆盖**

- 已由 `tests/test_m4_preview_reveal.py::test_preview_lists_keeper_and_removals_per_group`、`test_preview_items_selects_explicit_keeper`、`test_apply_with_explicit_keeper_moves_the_other_cluster` 覆盖逐组 keeper、逐组 removals 与显式 keeper 执行。
- 已由 `tests/test_web_disposal.py::test_apply_preview_endpoint`、`test_apply_endpoint_moves_files_and_reports_progress`、`test_apply_endpoint_plan_is_single_use` 覆盖预览 → 执行 → 单次计划。
- 已由 `tests/test_web_plan.py::test_token_covers_every_executable_group`、`test_plan_from_token_round_trip` 覆盖计划令牌覆盖所有可执行组。
- 已由 `tests/test_m4_report_meta.py::test_view_summary_savings_matches_freed_by_keeper` 覆盖视图汇总与 keeper 可释放量同源。
- 已由 `tests/test_web_state.py::test_apply_marks_handled_and_refreshed_view_keeps_it` 覆盖执行后状态回填与刷新保持。
- 组卡、抽屉、预览弹窗的实际渲染与逐组控件：**需人工执行**；逐组 keeper 单选与逐组明细已实现，见 D2/D5，浏览器实测通过但完整手工流程仍需走一遍。

---

### J4 执行后刷新页面，隔离区入口仍在；还原一组；冲突时选「保留两者」

**对应**：PLAN §6-4。

**前置条件**

- 已完成 J3 的一次小规模执行（至少 1 个组，2 个以上文件在隔离区）。
- 记录被移动文件的原始路径和文件名；保留文件仍在原处。
- 默认隔离区由后端解析：优先 `<盘符>:\_dupfind_trash`，盘符根不可写时回退到同盘可写位置（见 D3）。

**操作步骤**

1. 在结果页按 F5 刷新浏览器；确认当前结果自动恢复、顶栏「隔离区」入口仍可见，且结果页仍显示已处置组。
2. 点击「隔离区」，记录隔离区路径、“本结果可还原 N 个文件”的统计口径提示，以及批次信息。
3. 回到结果页，筛选「已处置」，展开刚处置的组，点击「还原此组」；在还原预览中核对组/文件列表与目标路径，点击「还原」。
4. 验证原路径文件已恢复，保留文件仍在；隔离区中该组记录变为已还原/空。
5. 再次处置同一组（或另选一组），然后在其原路径手工新建一个同名文件，制造冲突。
6. 再次点击「还原此组」，在冲突提示中选择「保留两者」，执行；确认原位置已有文件保持不变，同时出现 `.restored-N` 后缀的恢复副本。

**期望结果**

- 刷新后隔离区入口仍存在；当前结果能自动恢复（`/api/meta` 的 `lastReport`）。
- 还原一组只影响该组，不误还原其他批次。
- 冲突时 Web 只提供「跳过」「保留两者」；选择「保留两者」生成改名副本，绝不覆盖已有文件。
- Web 不提供 `overwrite`；CLI 的 `--on-conflict overwrite` 不属于 Web 验收。

**判定标准**

- 通过：刷新后入口与结果状态保持；还原文件回到原路径；冲突文件未被覆盖，改名副本存在；其他组未被误还原。
- 不通过：刷新后入口消失；还原错组/错文件；冲突时覆盖了已有文件；或 Web 暴露了「覆盖」选项。
- 标准用户扫描 C: 且 `C:\_dupfind_trash` 不可写时，Web 已改为消费后端默认隔离区（同盘回退，见 D3），不再需要手工建目录；该场景仍需人工确认一次。

**自动化覆盖**

- 已由 `tests/test_web_state.py::test_apply_marks_handled_and_refreshed_view_keeps_it` 覆盖处置后刷新视图的状态保持。
- 已由 `tests/test_web_disposal.py::test_restore_endpoint_brings_files_back`、`test_restore_group_endpoint_only_restores_selected_group` 覆盖还原与组级选择。
- 已由 `tests/test_negative_restore.py::test_token_restore_rename_conflict`、`test_token_restore_skip_conflict` 覆盖 rename/skip 冲突。
- 已由 `tests/test_restore.py::test_restore_conflict_rename_preserves_both`、`test_move_back_does_not_overwrite_existing_target`、`test_restore_rename_retries_after_target_appears` 覆盖不覆盖已有目标与改名重试。
- 已由 `tests/test_m3_trash_center.py::test_restore_with_token_restores_selected_group` 覆盖令牌还原选定组。
- 刷新后导航入口、浏览器 F5 体验与冲突弹窗文案：**需人工执行**。
- 前端还原已切到 restoreToken 链路（D8 已解决）：预览签发令牌，执行只发 `{trash, restoreId, restoreToken, groupIds}`；预览后变化 → 409/422 提示并刷新。浏览器实测见 D8。

---

### J5 清空隔离区：先看预览，勾选「我已知晓」后点危险按钮，完成后显示实际释放

**对应**：PLAN §6-5；与 U4 的清空门禁分开记录。

**前置条件**

- 隔离区中有至少 2 个文件和一条有效 manifest；其中至少 1 个文件来自本结果。
- 记录隔离区文件清单、总逻辑大小与物理占用；记录 `.dupfind-trash.json` 是否存在。
- 当前没有正在运行的处置/还原任务（否则会 `trash_busy`）。

**操作步骤**

1. 打开「隔离区」，点击「清空隔离区…」。
2. 观察确认弹窗：是否先展示事实（隔离区路径、“本结果可还原 N 个文件”、大小、统计口径、其他结果批次、未登记文件警告）。
3. 在未勾选「我已知晓，无法恢复」时，尝试点击「永久删除隔离区内容」；确认按钮应为禁用状态（点击无效）。
4. 勾选「我已知晓，无法恢复」，确认危险按钮变为可用；点击它。
5. 在进度框等待完成，记录「已删除」「实际释放」「失败」三个数字；完成后刷新页面。
6. 检查隔离区目录：文件应被删除；`.dupfind-trash.json` marker 是否保留；隔离区视图是否显示为空或只剩记录。
7. 若制造一个被占用/只读文件，重复步骤 1–5，确认失败文件有原因、其余文件继续处理。

**期望结果**

- 清空前必须看到事实；未勾选时危险按钮不可用；勾选后才可执行。
- 不要求输入文字；「我已知晓，无法恢复」是唯一确认门槛。
- 完成后显示**实际释放**（物理/分配口径），不是移动前的估算；失败文件有明确原因，不能静默丢失。
- marker 默认保留（`empty` 默认保留 manifest/marker，便于追溯）；隔离区目录仍存在但为空。

**判定标准**

- 通过：步骤 2、3、4、5、6 全部满足；实际释放数字有来源（任务字段 `emptiedText`）；没有出现“估算当实际”。
- 不通过：未勾选就能删除；需要输入 `DELETE`；完成只显示估算；失败文件无原因；marker 被误删导致隔离区身份丢失。
- D7 已解决（2026-11-30）：清空确认调用 `/api/empty/preview`，展示文件数、可释放、批次与未登记文件计数，执行时携带 fingerprint；指纹不可用/缺失时按钮禁用（契约不变量 6）。按 PLAN 的“清空预览”口径可以判定通过。

**自动化覆盖**

- 已由 `tests/test_web_disposal.py::test_empty_endpoint_requires_confirm`、`test_empty_endpoint_reports_which_file_failed` 覆盖 `confirm:true` 门禁与失败原因。
- 已由 `tests/test_m3_trash_center.py::test_empty_requires_confirm_with_contract_body`、`test_empty_with_matching_fingerprint_succeeds`、`test_empty_preview_reports_unregistered_files`、`test_empty_preview_is_read_only` 覆盖确认、fingerprint 与未登记文件预览。
- 已由 `tests/test_m3_trash_inspect.py::test_empty_uses_inspection_and_reports_batches`、`test_empty_refuses_truncated_trash` 覆盖 inspection 与 truncated 拒绝。
- 已由 `tests/test_restore.py::test_empty_removes_files_and_keeps_manifests`、`test_empty_actual_freed_excludes_external_hardlinks`、`test_empty_removes_readonly_files`、`test_empty_reports_why_a_file_could_not_be_removed` 覆盖实际释放、只读与失败原因。
- 已由 `tests/test_negative_trash.py::test_empty_requires_explicit_confirm`、`test_empty_rejects_fingerprint_after_mtime_change`、`test_empty_rejects_busy_trash` 等负向用例覆盖确认、指纹变化和锁。
- 按钮禁用、勾选门槛、取消默认聚焦与弹窗文案：**需人工执行**；清空 UI 已调用 `/api/empty/preview` 并携带 fingerprint（D7 已解决）。

---

### J6 加载损坏 JSON：旧结果不可操作；partial 结果只读

**对应**：PLAN §6-6。

**前置条件**

- 已有一份正常报告，且能在「最近结果」中看到。
- 报告目录（推荐用启动参数 `--report-dir D:\dupfind-lab\reports`）中放入：
  - `broken.json`：内容为非法 JSON，例如只写 `{ "version": 1, "scan": `；
  - `partial.json`：复制一份正常报告，并把 `scan.partial` 改为 `true`；若要验证覆盖账，另用真实扫描取消生成 partial 报告（见 J8）；
  - 可选 `unsupported.json`：把 `version` 改为不支持的值。
- 记录正常报告的路径，便于对照。

**操作步骤**

1. 先在「最近结果」中打开正常报告，确认结果页、概览、组卡可操作。
2. 点击 `broken.json`。观察页面是否显示常驻错误「无法加载这份结果：…」，旧结果是否被清空，是否还残留可勾选的组或可点的「预览并处置」。
3. 尝试在加载失败的状态下按组勾选/预览；确认没有任何可写操作。
4. 点击 `partial.json`。观察顶栏是否显示「不完整」徽标、结果页是否出现「这次扫描没有完成，只能查看结果，不能清理。」；确认组卡没有复选框，预览/执行入口不可用。
5. 在 partial 结果页查看覆盖账（若报告有 `scan.coverage`）；确认可滚动、可筛选、可查看跳过原因，但不能清理。
6. 如果隔离区里已有可还原文件，确认 partial 结果下的还原/清空入口仍可用（PLAN：查看/还原/清空隔离区仍可用）。

**期望结果**

- 损坏 JSON：加载失败后整页只读，旧报告**必须消失**，不能对着上一份报告继续处置。
- partial：只读横幅、无复选框、`canPreview=false`、`canApply=false`；查看与还原不受影响。
- 不支持的版本或格式错误：错误可读，不崩溃；错误码/文案能区分“不存在/格式非法/不可用”。
- 扫描本身不因加载失败而修改文件。

**判定标准**

- 通过：步骤 2、3、4、5 全部满足；加载失败后旧视图不可操作；partial 无法清理但可查看。
- 不通过：加载失败仍保留旧组的勾选；partial 仍能勾选/预览；页面崩溃或显示“没有结果”而不是明确错误。
- 「最近结果」只列出报告目录中的 `*.json`（排除 `*.state.json`）；Web 没有“选择任意 JSON 文件”的通用文件选择器，因此本项通过“把测试报告放入报告目录，再在最近结果中点击”执行。这是当前实现的入口限制，不是产品承诺。

**自动化覆盖**

- 已由 `tests/test_negative_apply.py::test_preview_rejects_non_json_report`、`test_preview_rejects_broken_json_report`、`test_preview_rejects_unsupported_report_version`、`test_preview_rejects_illegal_report_entry_path` 覆盖损坏/非法/版本错误报告。
- 已由 `tests/test_negative_gate_api.py::test_report_rejects_invalid_json`、`test_report_rejects_directory_with_json_suffix` 覆盖 `/api/report` 的加载错误。
- 已由 `tests/test_web_disposal.py::test_preview_rejects_partial_report`、`tests/test_web_plan.py::test_preview_rejects_partial_report`、`tests/test_negative_apply.py::test_preview_rejects_partial_report_before_expiry` 覆盖 partial 清理门禁。
- 已由 `tests/test_report_snapshot.py::test_capabilities_close_cleaning_for_partial_report` 覆盖 partial 的 `canPreview/canApply=false`。
- 页面加载失败时旧视图清空、常驻错误文案与只读渲染：**需人工执行**。

---

### J7 AppData/系统路径不可移动；组内敏感路径只移普通副本；页面无放行入口

**对应**：PLAN §6-7；与 U5 共用证据。

**前置条件**

- 在测试盘构造三组文件，全部在 `D:\dupfind-lab\j7` 下：
  1. 混合组：`AppData\config.bin`（受保护）与 `photo.bin`（普通）内容完全相同；
  2. 全受保护组：`AppData\a.bin` 与 `AppData\b.bin` 内容完全相同；
  3. 普通对照组：`normal-a.bin` 与 `normal-b.bin` 内容完全相同。
- 这里的 `AppData` 是测试根下的目录名，不是真实 `%LOCALAPPDATA%`；保护判定按路径段名生效。真实 `%LOCALAPPDATA%` 分支可在隔离测试账户下另行验证，但不要移动真实程序数据。
- 系统路径分支：若标准用户可在 `C:\Windows\Temp` 下创建测试文件，可复制一对到 `C:\Windows\Temp\dupfind-j7`；否则只做只读探测，并在记录中写“未执行（环境限制）”。

**操作步骤**

1. 扫描 `D:\dupfind-lab\j7`；结果页默认可能把程序数据折叠。点击「只看程序数据」或类型 chip 中的「程序数据」，找到混合组与全受保护组。
2. 展开混合组。核对“将保留”是否为 `AppData\config.bin`，“将移走”是否为 `photo.bin`；页面应显示 `受保护 · soft` 一类标签与「受保护副本必须保留」说明（D4）。
3. 将混合组加入清单，打开「预览并处置」，核对预览中的 keeper 与 removals；执行后检查 `AppData\config.bin` 仍在原处、`photo.bin` 已进入隔离区。
4. 尝试勾选全受保护组。按 PLAN，受保护/隔离区副本不可选，且应说明原因；页面应禁用其复选框、标 `全受保护`，并在组底给出不可处置原因（D4）。
5. 若通过键盘或其他方式绕过禁用状态提交了全受保护组，确认预览仍把它标为跳过（跳过码 `protected`/`not_actionable`），不产生可执行计划，不移动文件。
6. 在扫描页、结果页、清单抽屉、预览弹窗、隔离区页搜索「放行」「忽略保护」「仍然移动」「allow override」等入口；确认没有可由用户关闭保护的控件。
7. 系统路径分支：对 `C:\Windows\Temp`（若可写）重复“扫描 → 组卡 → 预览”；确认受保护簇不会被移走；若无法构造，标记跳过并引用自动化证据。

**期望结果**

- 混合组：受保护簇强制保留，只移走普通副本；执行后受保护文件逐字节不变。
- 全受保护组：不可处置，不产生计划，不移动任何文件；页面应解释“受保护/程序数据”原因。
- 页面没有任何“放行”“仍然移动受保护文件”的入口；`protection.summary().allowOverride` 为 `false`，Web 不提供覆盖开关。
- 系统目录（`C:\Windows` 等）与 `AppData`/`ProgramData`/`Program Files` 路径不会被移动；配置文件 `exempt` 不是 Web 放行入口。

**判定标准**

- 通过：混合组只移普通副本；全受保护组零移动；页面无放行入口；执行前后受保护文件哈希一致。
- 不通过：受保护文件被移动/删除；全受保护组仍能执行；页面出现放行开关；受保护文件被当作 keeper 之外的可移走项。
- 前端已渲染 `protectedFiles/actionable/blockReason/clusterMeta[].protected`（D4，2026-11-30）：受保护组标 `受保护 · N`/`全受保护`，全受保护组复选框 disabled 并显示不可处置原因。按 PLAN “受保护/隔离区副本不可选并说明原因”可判定通过。
- 系统路径分支无法在标准用户环境构造时只能 SKIP，不得用“没看到问题”判通过；以 `tests/test_p0_regressions.py::test_protected_reason_blocks_system_paths` 等自动化证据补充。

**自动化覆盖**

- 已由 `tests/test_m6_protection.py::test_program_data_cluster_is_kept_not_abandoned`、`test_two_program_data_clusters_cannot_be_disposed`、`test_view_marks_protection`、`test_summary_is_read_only_and_has_no_override`、`test_config_can_only_add_protection`、`test_hard_protection_beats_soft_and_cannot_be_disabled` 覆盖保护策略、视图标记与无放行。
- 已由 `tests/test_p0_regressions.py::test_protected_reason_blocks_system_paths`、`test_protected_reason_cannot_be_bypassed`、`test_protected_group_is_skipped_not_moved`、`test_protected_removal_skipped_but_user_keep_allowed`、`test_protected_cluster_overrides_keep_mode`、`test_two_protected_clusters_refused`、`test_interactive_choice_cannot_remove_protected` 覆盖硬保护、单簇保留、两簇拒绝与交互选择不能移保护文件。
- 已由 `tests/test_m4_report_meta.py::test_can_keep_excludes_ordinary_clusters_when_protected_present` 覆盖“有受保护簇时普通簇不可作 keeper”。
- 页面上保护标签/原因、无放行入口与全受保护组复选框状态：**需人工执行**；前端渲染已由浏览器实测覆盖（见 D4），完整手工流程仍需走一遍。

---

### J8 扫描中取消 → partial 报告 → 不能清理，可查看覆盖账

**对应**：PLAN §6-8。

**前置条件**

- 准备一个扫描时间足够长的目录（例如包含几千个小文件的测试目录，或测试盘上一个较大的只读目录）；不要在真实系统盘上为了“拖时间”制造大量文件。
- 记录测试目录文件数与总大小。
- 浏览器控制台不打开过滤，便于观察网络请求（可选）。

**操作步骤**

1. 选择大目录，点击「开始扫描」。
2. 在进度仍在“查看文件夹/整理候选/核对内容”阶段时，点击「取消扫描」。
3. 等待界面提示「扫描已取消，已保存不完整结果」；记录是否自动进入完成页，或需要点击「查看结果」。
4. 打开结果页，确认顶栏显示「不完整」徽标、结果页横幅「这次扫描没有完成，只能查看结果，不能清理。」
5. 确认组卡没有复选框；尝试点击「预览并处置」/批量按钮，确认不可用。
6. 查看覆盖账：记录「同大小的文件」「已完整核对」「未核对」以及跳过面板中的「未处理」数量；确认“未处理”与取消时的进度大致一致。
7. 打开「隔离区」确认清空/还原入口仍可用（如果之前有隔离文件）；不要在本项执行清空。

**期望结果**

- 取消后报告保存且 `partial=true`；结果可查看，但清理入口关闭。
- 覆盖账保留已发现数据与未处理原因，不能把 partial 结果伪装成完整结果。
- 扫描取消不修改源文件；已生成的 partial 报告可用于查看/还原已有隔离内容。
- CLI 对照：扫描被中断时退出码为 130，并打印「扫描被中断，报告已保存（partial=true）」；Web 无此退出码，但报告状态应一致。

**判定标准**

- 通过：步骤 3、4、5、6 全部满足；partial 报告确实落盘；无任何可写清理入口；覆盖账可读。
- 不通过：取消后没有报告；结果仍可勾选/预览；覆盖账把未处理计为 0 或隐藏；取消导致文件变化。
- 取消与完成存在竞态：若点击取消时扫描刚好完成，得到的是完整报告而不是 partial；此时应重试一次并在记录中写明，不能把完整报告当 partial 通过。

**自动化覆盖**

- 已由 `tests/test_coverage.py::test_unprocessed_when_cancelled_during_verify`、`test_unprocessed_when_traversal_partial`、`test_report_writes_and_reloads_coverage` 覆盖取消/遍历不完整时的覆盖账分区与报告重载。
- 已由 `tests/test_negative_apply.py::test_preview_rejects_partial_report_before_expiry`、`tests/test_report_snapshot.py::test_capabilities_close_cleaning_for_partial_report` 覆盖 partial 清理门禁。
- 已由 `tests/test_negative_gate_api.py::test_scan_cancel_unknown_task_returns_404` 覆盖取消未知任务。
- Web 扫描取消按钮到 partial 报告落盘、完成页显示与覆盖账渲染的完整链路：**无自动化 E2E 覆盖，需人工执行**；不要用 `test_unprocessed_when_cancelled_during_verify` 冒充浏览器流程。

---

## 2. Windows 手工矩阵 W1–W8

### W1 标准用户、无管理员

**前置条件**

- Windows 10/11 x64；一个不属于 Administrators 组的本地/域账户，或已启用 UAC 且未提升的标准用户。
- 已构建安装包 `dist\installer\dupfind-0.2.0-setup.exe`（需先用 `packaging\build.ps1` 重建；当前工作区只有 0.1.0）。

**操作步骤**

1. 打开 PowerShell，执行：
   ```powershell
   ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
   ```
   记录返回值。
2. 双击安装包，完成安装；观察是否弹出 UAC 提权。
3. 从开始菜单/安装目录启动 `dupfind.exe`；执行一次小规模扫描、预览、处置、还原。
4. 打开命令行运行 `dupfind-cli.exe version`。

**期望结果**

- `IsInRole(Administrator)` 为 `False`。
- 安装与运行全程无 UAC 提权；安装目录在 `%LOCALAPPDATA%\Programs\dupfind`。
- 扫描/预览/处置/还原均可用；CLI 打印版本与报告格式。

**判定标准**

- 通过：步骤 1 为 `False`，且步骤 2–4 全部成功、无 UAC。
- 不通过：弹出管理员提权；必须右键“以管理员身份运行”；安装到 `Program Files`；CLI 无法启动。
- 如果测试账户实际属于 Administrators（即使 UAC 过滤），本项只能 SKIP，不能判通过。

**自动化覆盖**

- 安装、静默安装/卸载与启动由 `packaging/smoke_packaged.py` 覆盖（发布门禁脚本，不是 pytest）；`docs/release-gate.md` #1 记录当前环境为标准用户通过。
- 账户是否标准用户、UAC 是否弹出：**无 pytest 覆盖，需人工执行**。

---

### W2 硬链接

**前置条件**

- NTFS 测试卷（如 D:），目录 `D:\dupfind-lab\w2`。
- 准备 `a.txt`（内容大于 1 KiB）与 `b.txt`；二者为同一物理文件的硬链接；可选 `c.txt` 为同内容普通副本。

**操作步骤**

1. 以管理员或标准用户（`fsutil hardlink create` 通常需要写权限，不需要管理员，具体看卷策略）执行：
   ```powershell
   fsutil hardlink create D:\dupfind-lab\w2\b.txt D:\dupfind-lab\w2\a.txt
   ```
2. 用 `fsutil hardlink list D:\dupfind-lab\w2\a.txt` 确认两个路径指向同一文件；记录文件 ID（`fsutil file queryfileid`）。
3. 在 Web 中扫描 `D:\dupfind-lab\w2`（按内容核对）；找到该组，确认状态为「硬链接」/「同一个文件的多个名字」，可释放为 0 或按物理占用计算。
4. 尝试勾选该组；确认不能作为普通重复文件处置（硬链接组不应提供“移走一份就释放空间”的误导）。
5. 若有 `c.txt` 普通副本，确认工具把硬链接簇与普通副本分开计算：整簇共享，普通副本才可移走。

**期望结果**

- 硬链接组被识别为 shared；`savingsBytes=0`（整组只有一份物理数据），不提供普通重复清理。
- 混合组：硬链接簇只算一份物理占用，普通副本可移走；可释放量按物理占用计算。
- 文件 ID 在操作前后不变；不会删除同一物理文件的另一路径。

**判定标准**

- 通过：步骤 2、3、4、5 全部满足；共享组不出现“可释放 X”的虚假收益；没有误删路径。
- 不通过：把硬链接当作两个独立副本；报告可释放空间大于实际；清理硬链接组导致数据丢失。

**自动化覆盖**

- 已由 `tests/test_hardlink_acceptance.py::test_case_06_hardlinks_are_shared_and_not_counted` 覆盖硬链接组共享与不计收益。
- 已由 `tests/test_p0_regressions.py::test_savings_zero_when_single_physical_file`、`test_savings_counts_mixed_hardlink_cluster`、`test_plan_group_can_dispose_mixed_hardlink_group` 覆盖零收益、混合簇收益与混合组处置。
- 已由 `tests/test_m4_report_meta.py::test_view_clusters_shape_matches_frontend` 覆盖视图的 clusters 形状。
- 真机 `fsutil` 创建、文件 ID 探查与页面显示：**需人工执行**。

---

### W3 Junction

**前置条件**

- NTFS 测试卷；标准用户通常可以创建 junction（`mklink /J` 不需要管理员，符号链接 `/D` 才可能需要）。
- 准备目标目录 `D:\dupfind-lab\w3\target`（内含重复文件）与空目录 `D:\dupfind-lab\w3\root`。

**操作步骤**

1. 创建 junction：
   ```powershell
   cmd /c mklink /J D:\dupfind-lab\w3\root\link D:\dupfind-lab\w3\target
   ```
   确认 `link` 是 junction（`dir /AL` 或 PowerShell `Get-Item ... | Format-List LinkType,Target`）。
2. 扫描 `D:\dupfind-lab\w3\root`；确认扫描器不跟随 junction 进入 `target`（结果中不应出现 `root\link\...` 作为重复文件来源；覆盖账如有“跳过/未处理”应可解释）。
3. 用 CLI 对 junction 路径做安全探测：
   ```powershell
   F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -m dupfind.cli empty D:\dupfind-lab\w3\root\link --dry-run
   ```
   以及不带 `--dry-run` 的拒绝路径（注意：**不要**真正清空 `target`；若命令要求确认，直接取消）。
4. 扫描 `D:\dupfind-lab\w3\target` 与包含 junction 的根，确认同一物理文件不会被 junction 路径重复计入；清理 root 下文件不会删除 target 内容。
5. 记录 junction 创建是否成功；若系统禁用 junction 或标准用户无权限，标记 SKIP。

**期望结果**

- 扫描不跟随 junction 造成重复或越界；junction 本身不被当成普通目录递归。
- `empty` 拒绝 junction 根或不会沿 junction 删除目标内容；目标目录文件保持不变。
- canonical 路径解析能识别 junction 叶子，避免同一路径两种写法绕过隔离区/保护判断。

**判定标准**

- 通过：步骤 2、3、4 全部满足；target 中文件未被删除；扫描结果没有 junction 伪重复。
- 不通过：扫描进入 junction 并把 target 文件当重复；清空删除 target 内容；路径规约被 junction 绕过。
- 当前自动化中 junction 用例在无法创建 junction 的环境会 SKIP；真机 SKIP 不等于通过。

**自动化覆盖**

- 已由 `tests/test_restore.py::test_empty_does_not_follow_junction`、`test_empty_prune_does_not_touch_junction_target`、`test_empty_refuses_junction_root` 覆盖清空不跟随 junction 与拒绝 junction 根。
- 已由 `tests/test_safety_cache.py::test_canonical_directory_resolves_junction_leaf` 覆盖 canonical 解析。
- junction 创建、资源管理器观察与实际文件保留：**需人工执行**；测试可能在无法创建 junction 时跳过。

---

### W4 长路径

**前置条件**

- Windows 10/11，NTFS；允许创建超过 260 字符的路径（可通过组策略 `LongPathsEnabled=1`，或使用 `\\?\` 前缀工具创建）。
- 在 `D:\dupfind-lab\w4` 下创建嵌套目录，使某个重复文件的完整路径超过 260 字符；准备两个同内容文件。

**操作步骤**

1. 用 PowerShell/资源管理器/7-Zip 创建长路径测试文件；记录完整路径长度。
2. 在 Web 中扫描 `D:\dupfind-lab\w4`（或包含长路径的测试根）；确认组卡能显示完整路径（可横向滚动/换行），不崩溃。
3. 执行小规模处置，把长路径副本移入隔离区；确认移动成功、报告/任务中路径完整。
4. 执行还原，确认长路径文件回到原位置。
5. 用 CLI `empty` 对一个包含长路径文件的隔离区做 dry-run 与真实清空（测试数据）；确认长路径删除成功，无 `MAX_PATH` 错误。
6. 可选：把报告写到长路径目录，确认探针与报告路径无截断。

**期望结果**

- 扫描、处置、还原、清空均支持长路径；路径在报告与界面中不截断、不产生 `\\?\` 乱码。
- 真实释放与失败原因能正确对应；长路径冲突目标能生成 `.restored-N` 而不是覆盖。

**判定标准**

- 通过：步骤 2–5 全部成功；文件内容哈希一致；无路径截断或崩溃。
- 不通过：长路径扫描漏文件；移动/还原报 `MAX_PATH`；隔离区 marker/manifest 丢失；删除到错误路径。

**自动化覆盖**

- 已由 `tests/test_restore.py::test_empty_deletes_files_beyond_max_path`、`test_trash_marker_supports_long_trash_root` 覆盖长路径删除与长隔离区 marker。
- 已由 `tests/test_p0_regressions.py::test_trash_target_detects_collision_on_long_path` 覆盖长路径冲突目标检测。
- 页面渲染、资源管理器操作与真机长路径创建：**需人工执行**。

---

### W5 只读文件

**前置条件**

- 测试目录 `D:\dupfind-lab\w5`，准备一对同内容文件；给其中一个副本设置只读属性：
  ```powershell
  attrib +R D:\dupfind-lab\w5\copy-readonly.bin
  ```

**操作步骤**

1. 扫描测试目录；确认只读文件仍被扫描、仍能参与重复组。
2. 执行处置，把只读副本移入隔离区；确认移动成功，保留文件未被修改。
3. 在隔离区中清空该只读文件；确认删除成功，失败计数为 0。
4. 还原该只读文件；确认属性/内容与移动前一致（或至少文件内容一致；属性差异需记录）。

**期望结果**

- 只读属性不阻止扫描、移动、清空；源文件内容不变。
- 清空完成后实际释放包含该文件；没有“只读导致失败”的误报。

**判定标准**

- 通过：步骤 1–4 全部成功；文件哈希一致；没有因只读而跳过或崩溃。
- 不通过：只读文件被扫描遗漏；移动/清空失败且无原因；属性导致误删其他文件。

**自动化覆盖**

- 已由 `tests/test_scan_acceptance.py::test_case_07_readonly_file_still_scanned` 覆盖只读文件仍被扫描。
- 已由 `tests/test_negative_apply.py::test_apply_moves_readonly_removal` 覆盖只读副本移动成功。
- 已由 `tests/test_restore.py::test_empty_removes_readonly_files` 覆盖只读文件清空。
- 真机 `attrib` 与资源管理器观察：**需人工执行**。

---

### W6 被占用文件

**前置条件**

- 测试目录 `D:\dupfind-lab\w6`，至少 3 个同内容文件；其中一个文件在测试期间保持独占打开。
- 使用 PowerShell 打开并持有文件句柄（示例）：
  ```powershell
  $fs = [System.IO.File]::Open('D:\dupfind-lab\w6\locked.bin', 'Open', 'ReadWrite', 'None')
  # 保持窗口/会话不关闭，直到步骤 4 结束
  ```

**操作步骤**

1. 在文件被独占打开期间扫描测试目录；确认扫描能完成（或明确记录读取失败/权限拒绝），不崩溃。
2. 选择包含被占用文件的组执行处置；确认其他副本正常移动，被占用文件失败并给出原因；任务状态应为“部分失败/失败”而不是静默成功。
3. 打开隔离区，尝试清空；制造另一个被占用文件（或保持同一文件若已进入隔离区），确认失败文件有原因，其他文件继续删除。
4. 尝试还原一个被占用的隔离区文件；确认任务失败并保留文件在隔离区，其他文件不丢失。
5. 关闭文件句柄后重试，确认可成功。

**期望结果**

- 被占用文件不会被静默删除/移动；失败计数与原因可见；其余文件按计划继续。
- 清空时失败文件保留在隔离区，manifest 不被误删；还原失败时文件仍在隔离区。
- 关闭句柄后重试可成功（或在锁释放后下一次任务成功）。

**判定标准**

- 通过：步骤 2–5 全部满足；失败原因明确；没有数据丢失；任务不挂起。
- 不通过：任务崩溃/500；把失败当成功；失败文件从隔离区消失；后续任务永久 busy。

**自动化覆盖**

- 已由 `tests/test_negative_apply.py::test_apply_reports_failed_when_removal_is_locked` 覆盖移动时被占用失败与其余继续。
- 已由 `tests/test_restore.py::test_empty_reports_why_a_file_could_not_be_removed` 覆盖清空失败原因。
- 已由 `tests/test_negative_restore.py::test_token_restore_locked_payload_fails_task` 覆盖还原被占用失败。
- 真机独占句柄、界面失败展示与重试：**需人工执行**。

---

### W7 可移动盘

**前置条件**

- 一个可移动 USB 盘（如 E:，确认是 removable 而非固定盘），NTFS 或 exFAT 均可；准备测试目录与重复文件。
- 记录盘符、卷标、文件清单；确保盘上有至少 2 GiB 空闲。

**操作步骤**

1. 在 Web 中打开扫描页，确认盘符快捷入口包含该可移动盘；选择盘上的测试目录扫描。
2. 完成一次小规模处置，确认隔离区由后端解析到该盘（默认 `E:\_dupfind_trash`，见 D3）；文件实际移入该盘隔离区。
3. 退出/关闭 Web，拔下并重新插入 USB 盘；重新打开 Web，加载报告/隔离区，确认文件仍在隔离区、可还原。
4. 构造跨盘隔离区请求：若通过配置或 API 把隔离区指向 C: 而报告在 E:，确认被拒绝（错误码 `trash_invalid`/同盘校验），不跨盘移动。
5. 记录可移动盘被系统识别为 removable 的证据（如 PowerShell `Get-Volume`/`Get-Disk`）。

**期望结果**

- 可移动盘可扫描、处置、还原、清空；隔离区与报告同盘；拔插后数据仍可用。
- 跨盘隔离区被拒绝，不产生跨盘移动。
- 不把可移动盘误判为固定盘而走错误回退。

**判定标准**

- 通过：步骤 1–3 全部满足；跨盘被拒绝；拔插后还原成功。
- 不通过：Web 不列出可移动盘；隔离区跑到 C: 导致跨盘；拔插后隔离区丢失；跨盘请求被接受。
- 如果手头没有可移动盘，本项 BLOCKED，不能用固定盘模拟判通过；自动化只能覆盖路径逻辑，不能覆盖真实拔插。

**自动化覆盖**

- 已由 `tests/test_app_paths.py::test_trash_dir_prefers_scan_root`、`test_trash_dir_falls_back_to_same_volume_appdata`、`test_trash_dir_refuses_cross_volume` 覆盖同盘优先、回退与跨卷拒绝。
- 已由 `tests/test_web_disposal.py::test_volumes_lists_only_local_drives_quickly` 覆盖卷列表的基本行为。
- 注意：`tests/test_negative_apply.py::test_apply_invalid_drive_trash_should_report_trash_invalid` 是 D9 修复后的回归用例（断言 422 `trash_invalid`）；它证明错误码路径，仍不能替代真实可移动盘/跨卷场景。
- 真实 removable 识别、拔插与 Web 入口：**需人工执行**。

---

### W8 无权限目录

**前置条件**

- 标准用户；准备 `D:\dupfind-lab\w8`，其中 `denied` 子目录的 ACL 拒绝当前用户读取/列出（用 `icacls` 设置，完成后恢复，避免影响其他测试）。
- 备选：使用系统自带的不可读目录（如 `C:\System Volume Information`）做只读探测，但不要尝试修改其 ACL。

**操作步骤**

1. 扫描 `D:\dupfind-lab\w8`；观察进度页“拒绝访问”计数和完成页覆盖账。
2. 确认扫描不崩溃；结果页仍可查看其他目录的重复组；`denied` 下的文件不被当成可清理项。
3. 查看覆盖账的“未处理/读取失败”是否包含被拒绝目录；若扫描被判 partial，确认清理入口关闭。
4. 尝试对 `denied` 路径执行处置/还原（如果报告中意外出现）；确认被拒绝或跳过，不删除任何文件。
5. 恢复 ACL，重新扫描；确认拒绝访问计数归零、该目录文件正常参与。

**期望结果**

- 无权限目录被计数并报告，不阻塞整个扫描（除非产品决定 partial）；不泄露文件名到可清理列表。
- 覆盖账能解释“权限拒绝/未处理”；用户知道这次扫描不完整（若确实 partial）。
- 不因权限错误崩溃或返回 500；恢复 ACL 后可正常扫描。

**判定标准**

- 通过：步骤 1–3 全部满足；计数可见；没有误删；不崩溃。
- 不通过：扫描直接崩溃；无权限目录被当成空目录且无任何提示；报告把未读文件算作可清理；ACL 恢复后仍无法扫描。
- 自动化测试在管理员会话或 ACL 不生效时会 SKIP；本项 SKIP 不等于通过。

**自动化覆盖**

- 已由 `tests/test_scan_acceptance.py::test_case_07_access_denied_directory_counted` 覆盖权限拒绝目录计数（测试 docstring 内含手工步骤；在管理员/ACL 不生效环境下跳过）。
- 已由 `tests/test_coverage.py::test_unprocessed_when_traversal_partial` 覆盖遍历不完整时的未处理分区。
- 真机 ACL、进度页计数与恢复后的重扫：**需人工执行**。

---

## 3. M4 界面项 U1–U5

### U1 预览 → 执行同源

**对应**：PLAN M4「结果页 + 处置前核对」；J3 的界面细化。

**前置条件**

- 新鲜报告（24 小时内）；至少 2 个确认组，文件总数低于 20、总释放低于 1 GiB、组数低于 100（避免大额确认）。
- 记录每组 keeper、removals、freed 与隔离区路径。

**操作步骤**

1. 选择 2 组加入清单，打开「查看清单」抽屉，抄下顶部汇总：组数、保留份数、移走文件数、释放空间、隔离区路径。
2. 点击「预览并处置」，抄下预览弹窗的组数、文件数、释放空间、隔离区、按目录/扩展名、跳过原因。
3. 对照抽屉与预览；确认数字一致。预览弹窗的「逐组明细」展开后可核对每组 keeper 与 removals（D5）。
4. 点击「移入隔离区」，等待完成；记录任务字段「已移动/失败/释放」。
5. 到文件系统核对：每组 keeper 仍在原路径；removals 在隔离区；未选组未变化。
6. 刷新结果页，确认已处置组状态、可释放/已释放文案与执行结果一致。

**期望结果**

- 抽屉、预览、执行、磁盘四方一致；预览是执行的唯一依据（planToken），预览后不能换组/换 keeper。
- 执行后保留文件不移动；移走文件全部可在隔离区找到；没有跳过组被误执行。
- 预览弹窗已提供逐组明细，可完成 PLAN 的“逐项核对”要求（D5）。

**判定标准**

- 通过：步骤 2–5 数字与文件一一对应；没有计划外文件移动；刷新后状态正确。
- 不通过：抽屉与预览数字不一致；执行移动了预览外文件；keeper 被移走；预览弹窗无法核对逐组明细且产品仍声明“预览=执行”。
- 预览弹窗的逐组明细与抽屉口径一致（D5，2026-11-30 已补齐）。

**自动化覆盖**

- 已由 `tests/test_m4_preview_reveal.py::test_preview_lists_keeper_and_removals_per_group`、`test_preview_items_selects_explicit_keeper`、`test_apply_with_explicit_keeper_moves_the_other_cluster` 覆盖逐组计划与显式 keeper 执行。
- 已由 `tests/test_web_disposal.py::test_apply_endpoint_moves_files_and_reports_progress`、`test_apply_endpoint_plan_is_single_use`、`test_apply_preview_endpoint` 覆盖预览/执行/单次计划。
- 已由 `tests/test_m4_report_meta.py::test_view_summary_savings_matches_freed_by_keeper` 覆盖汇总同源。
- 已由 `tests/test_web_state.py::test_apply_marks_handled_and_refreshed_view_keeps_it` 覆盖刷新后的处置状态。
- 抽屉/预览/任务进度/刷新后的浏览器渲染：**需人工执行**。

---

### U2 100 组上限

**对应**：PLAN M4 批量硬上限；J3 的批量场景。

**前置条件**

- 报告包含至少 101 个确认组（每组 2 个同内容文件）。可在 `D:\dupfind-lab\u2` 生成 101 组、每组约 2 KiB 的测试文件，扫描时最小大小设为 0 或使用大于 1 KiB 的内容。
- 浏览器可打开结果页；当前没有其他处置任务。

**操作步骤**

1. 在结果页点击「本页 20 组」多次，或用组卡复选框累计选择；观察选择计数。
2. 当已选 100 组时，尝试再加入第 101 组；确认页面提示「一次最多 100 组，请分批处理」（或同义文案），第 101 组不被加入。
3. 确认页面没有“全部筛选结果”按钮；批量入口只有「本页 20 组」「当前筛选前 10 组」与本页复选框。
4. 对 100 组点击「预览并处置」；按 U1 核对预览。注意 100 组会触发大额确认（D6）。
5. 若使用 API 客户端，可尝试构造 101 组预览；服务端应返回 `batch_limit_exceeded`，磁盘零变化。

**期望结果**

- 前端最多选择 100 组，超过时明确提示，不静默截断；没有“全部”入口。
- 服务端同样拒绝 >100 组，返回 `batch_limit_exceeded`；拒绝时没有文件移动。
- 100 组是“最坏情况”，按 PLAN 应要求确认；当前 Web 要求输入 `DELETE`（D6）。

**判定标准**

- 通过：步骤 2、3 满足；服务端 101 组被拒绝；拒绝时零移动。
- 不通过：前端可选 101 组；静默只处理前 100 组；服务端接受 101 组；“全部筛选结果”存在并绕过上限。
- 100 组处置的确认方式若按 PLAN 应为勾选而非 DELETE，需按 D6 记录差异。

**自动化覆盖**

- 已由 `tests/test_web_plan.py::test_preview_rejects_more_than_100_groups`、`test_token_rejects_more_than_batch_limit` 覆盖服务端 100 组拒绝。
- 已由 `tests/test_m4_preview_reveal.py::test_preview_items_limits_batch_size` 覆盖 `items` 批量上限。
- 已由 `tests/test_negative_apply.py::test_apply_requires_confirm_for_hundred_groups`、`tests/test_web_disposal.py::test_apply_endpoint_requires_confirm_above_threshold` 覆盖 100 组确认。
- 前端选择上限、提示文案与“无全部入口”：**需人工执行**。

---

### U3 24 小时过期

**对应**：PLAN M4 时效门禁；J6 的过期分支。

**前置条件**

- 一份正常报告；报告目录可写。
- 生成一份 `expired.json`：复制正常报告，把 `scan.startedAt` 改为当前时间减 25 小时。示例（用绝对路径解释器）：
  ```powershell
  F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe -c "import json,datetime,pathlib; src=pathlib.Path(r'D:\dupfind-lab\reports\normal.json'); d=json.loads(src.read_text('utf-8')); d['scan']['startedAt']=(datetime.datetime.now().astimezone()-datetime.timedelta(hours=25)).isoformat(timespec='seconds'); pathlib.Path(r'D:\dupfind-lab\reports\expired.json').write_text(json.dumps(d,ensure_ascii=False),encoding='utf-8')"
  ```
- 可选生成 `just-under.json`（23 小时 59 分）与 `exactly-24h.json`（正好 24 小时），用于边界对照。

**操作步骤**

1. 在「最近结果」中打开 `expired.json`。
2. 观察顶栏徽标是否为「已过期」，结果页是否显示「这份结果已超过 24 小时或时间无法确认，只能查看；重新扫描后才能清理。」。
3. 确认组卡没有复选框，预览/执行入口不可用；查看/筛选/搜索仍可用。
4. 点击「重新扫描」，确认能回到扫描页；完成新扫描后新报告可清理。
5. 打开 `just-under.json`，确认仍可清理；打开 `exactly-24h.json`，确认按 `[startedAt, startedAt+86400)` 边界已经过期（正好 24 小时属于过期）。
6. 若隔离区有文件，确认过期结果下仍可还原/清空隔离区（PLAN：查看/还原/清空仍可用）。

**期望结果**

- 超过 24 小时或时间无法确认：`canPreview=false`、`canApply=false`，清理入口关闭；查看/还原/清空仍可用。
- 边界：`age < 86400` 新鲜；`age >= 86400` 过期；`startedAt` 缺失/非法按过期/fail-closed 处理。
- 拒绝时不会移动文件；错误码为 `report_expired`（API 层面）。

**判定标准**

- 通过：步骤 2–5 全部满足；边界正确；没有文件变化；新扫描后恢复。
- 不通过：过期结果仍可勾选/预览；把 24 小时整判为新鲜；时间非法却放行；过期结果无法查看。
- 不能只改系统时间而不改报告时间：新鲜度基于报告 `scan.startedAt`，不是文件 mtime。

**自动化覆盖**

- 已由 `tests/test_web_disposal.py::test_apply_preview_rejects_expired_report`、`test_apply_rejects_expired_report_before_moving`、`test_apply_preview_allows_report_just_under_24h`、`test_report_view_marks_expired_report_read_only` 覆盖过期拒绝、边界与只读。
- 已由 `tests/test_report_snapshot.py::test_snapshot_marks_expired_at_exactly_24h`、`test_capabilities_close_cleaning_for_expired_report`、`test_capabilities_close_cleaning_for_partial_report` 覆盖 24 小时边界与能力关闭。
- 已由 `tests/test_negative_apply.py::test_preview_rejects_report_without_started_at`、`test_preview_rejects_report_started_in_future` 覆盖时间缺失/未来时间。
- 已由 `tests/test_contracts.py::test_report_max_age_is_24_hours`、`test_report_freshness_boundary`、`test_report_freshness_just_before_boundary_is_still_fresh`、`test_report_freshness_just_after_boundary_is_expired` 覆盖契约边界。
- 页面徽标/横幅/“重新扫描”按钮：**需人工执行**。

---

### U4 partial 只读

**对应**：PLAN M4 partial 门禁；J6/J8 的界面细化。

**前置条件**

- 一份 `scan.partial=true` 的报告；优先用 J8 的真实取消生成，若时间不够，可复制正常报告并设置 `scan.partial=true`（此时只验证门禁，不验证覆盖账的真实性）。
- 报告目录可写，能在「最近结果」中打开。

**操作步骤**

1. 打开 partial 报告；确认顶栏「不完整」徽标与结果页横幅「这次扫描没有完成，只能查看结果，不能清理。」。
2. 确认组卡没有复选框；「预览并处置」、批量按钮、大额确认均不可用。
3. 尝试通过浏览器开发者工具直接调用 `POST /api/apply/preview`（可选，仅用于确认服务端也拒绝）；应得到 `report_partial`。
4. 查看结果页/覆盖账（如果有）是否可滚动、筛选、搜索；确认只读不等于“空白页”。
5. 如果隔离区有此前处置的文件，确认「还原」「清空隔离区」仍可用；partial 不阻塞隔离区操作。

**期望结果**

- partial：`canView=true`、`canPreview=false`、`canApply=false`、`canRestore=true`、`canIgnore=true`。
- 页面只读，但查看/还原/清空隔离区可用；不显示任何“可以清理”的误导。
- 服务端拒绝清理，返回 `report_partial`；拒绝时磁盘零变化。

**判定标准**

- 通过：步骤 1、2、4、5 全部满足；服务端拒绝；没有文件移动。
- 不通过：partial 仍显示复选框；预览/执行仍可用；页面空白无法查看；还原/清空被错误关闭。
- 只改 `partial=true` 而不改覆盖账时，覆盖账可能显示完整；此时只能判 U4 门禁通过，不能据此判 J8 覆盖账通过。

**自动化覆盖**

- 已由 `tests/test_web_disposal.py::test_preview_rejects_partial_report`、`tests/test_web_plan.py::test_preview_rejects_partial_report`、`tests/test_negative_apply.py::test_preview_rejects_partial_report_before_expiry` 覆盖 partial 清理拒绝。
- 已由 `tests/test_report_snapshot.py::test_capabilities_close_cleaning_for_partial_report` 覆盖能力位。
- 已由 `tests/test_coverage.py::test_unprocessed_when_cancelled_during_verify` 覆盖取消造成的未处理分区。
- 页面只读渲染与开发者工具拒绝验证：**需人工执行**。

---

### U5 组内敏感路径

**对应**：PLAN M4 受保护/隔离区副本不可选；J7 的界面细化。

**前置条件**

- 同 J7：混合组（`AppData\config.bin` + `photo.bin`）与全受保护组（`AppData\a.bin` + `AppData\b.bin`），均在测试盘。
- 新鲜报告；无其他处置任务。

**操作步骤**

1. 打开混合组，确认“将保留”是受保护的 `config.bin`，“将移走”是 `photo.bin`；检查是否有保护原因文案（当前可能无，D4）。
2. 尝试在组内改选 `photo.bin` 为 keeper；按 PLAN，受保护存在时普通簇不可作 keeper，应被禁止或说明原因。当前 Web 无逐组单选，记录为 D2/D4 的组合缺口。
3. 预览混合组；确认 `groups[]` 中 keeper 是受保护路径，removals 只含普通副本；执行后受保护文件仍在。
4. 选择全受保护组；按 PLAN 应不可选/不可执行且说明原因。当前若显示复选框，记录；继续预览，确认被跳过且不产生计划。
5. 在隔离区副本场景：若组内一份文件已在隔离区，确认该副本不能作为 keeper，也不能被再次移动；预览应把它标为 in_trash/跳过。

**期望结果**

- 受保护簇强制保留；普通簇可移走但不可作 keeper；隔离区副本不可作 keeper。
- 全受保护组不可处置；页面应解释原因（当前缺 UI，D4）。
- 预览与执行同源；没有受保护文件被移动；没有隔离区副本被当作 keeper 导致活文件被移走。

**判定标准**

- 通过：步骤 1、3、4、5 全部满足；受保护文件哈希不变；全受保护组零计划；页面给出原因。
- 不通过：受保护文件被移走；普通簇被选为 keeper 导致受保护文件进入 removals；隔离区副本作 keeper；全受保护组可执行。
- 前端已渲染保护标签/原因，且 `isDisposable` 检查 `actionable`/`movableClusters`（D4，2026-11-30）；按 PLAN 的“不可选并说明原因”可判定通过。

**自动化覆盖**

- 已由 `tests/test_m6_protection.py::test_program_data_cluster_is_kept_not_abandoned`、`test_two_program_data_clusters_cannot_be_disposed`、`test_explicit_keeper_rejects_moving_program_data`、`test_explicit_keeper_may_be_the_protected_cluster`、`test_view_marks_protection` 覆盖程序数据簇保留、两簇拒绝、显式 keeper 规则与视图标记。
- 已由 `tests/test_p0_regressions.py::test_protected_cluster_overrides_keep_mode`、`test_protected_removal_skipped_but_user_keep_allowed`、`test_two_protected_clusters_refused`、`test_interactive_choice_cannot_remove_protected` 覆盖保护优先、跳过与交互限制。
- 已由 `tests/test_m4_report_meta.py::test_can_keep_excludes_ordinary_clusters_when_protected_present` 覆盖普通簇不可作 keeper。
- 组卡保护文案、全受保护组复选框与页面原因展示：**需人工执行**；前端渲染已由浏览器实测覆盖（见 D4）。

---

## 4. 安装包发布门禁 P1–P8

> P1–P8 与 `docs/release-gate.md` #1–#8 对应。安装包相关自动化由 `packaging/smoke_packaged.py` 承担；它不是 `tests/` 下的 pytest 用例，引用时必须区分。

### P1 标准用户、无管理员可安装运行

**前置条件**

- 标准用户会话（`IsInRole(Administrator)` 为 `False`）；UAC 默认。
- 已构建的安装包与 `dupfind-cli.exe`。

**操作步骤**

1. 运行 0.1 的 PowerShell 检查，记录 `False`。
2. 双击安装包，按默认路径安装；观察 UAC。
3. 启动 GUI，完成一次扫描 → 预览 → 处置 → 还原。
4. 运行 `dupfind-cli.exe version`。

**期望结果**

- 无 UAC 提权；安装到 `%LOCALAPPDATA%\Programs\dupfind`；GUI/CLI 均可用；处置/还原正常。
- 标准用户可写用户数据目录与测试盘隔离区；不能写 `C:\_dupfind_trash` 时，CLI 与 Web 都走同盘回退（D3 已修）。

**判定标准**

- 通过：上述全部满足，且无 UAC；不通过：需要管理员、安装到 Program Files、CLI/GUI 启动失败。
- 账户实际是管理员时 SKIP，不判通过。

**自动化覆盖**

- 已由 `packaging/smoke_packaged.py` 覆盖静默安装、启动、卸载（发布门禁脚本，非 pytest）；`docs/release-gate.md` #1 有标准用户记录。
- 账户条件与 UAC 体验：**需人工执行**。

---

### P2 无 Python 环境可运行

**前置条件**

- 从未安装 Python 的 Windows 10/11 干净机器或干净虚拟机。
- 安装包。

**操作步骤**

1. 在干净机器上安装 dupfind。
2. 打开 cmd，把 PATH 临时限制为系统目录（模拟无 Python）：
   ```bat
   set "PATH=C:\Windows\System32;C:\Windows"
   where python
   ```
   `where python` 应找不到（或至少不是 dupfind 依赖的 Python）。
3. 运行 `dupfind-cli.exe version`；启动 `dupfind.exe`，确认 `/api/meta` 返回 200（可用浏览器或 PowerShell `Invoke-RestMethod`）。
4. 完成一次扫描/预览/处置/还原。

**期望结果**

- 不依赖系统 Python；CLI 与 GUI 均可启动；`/api/meta` 正常；核心闭环可用。
- 临时 PATH 限制不影响 PyInstaller 打包运行时。

**判定标准**

- 通过：步骤 2–4 全部成功；不通过：提示缺少 Python/模块，或必须安装 Python。
- 仅在开发机“没有激活 venv”不算无 Python 环境；必须干净机或 PATH 限制。

**自动化覆盖**

- 已由 `packaging/smoke_packaged.py` 覆盖 PATH 限制下的 CLI/GUI 冒烟（发布门禁脚本，非 pytest）；`docs/release-gate.md` #2 记录通过。
- 干净机安装与 GUI 闭环：**需人工执行**。

---

### P3 断网可运行

**前置条件**

- 目标机器可断开网络（拔网线/关闭 Wi-Fi/禁用网卡）；未安装 Python。
- 安装包与测试文件已在本地。

**操作步骤**

1. 断开网络；确认浏览器/`ping` 无法访问外网。
2. 安装 dupfind；启动 GUI；完成扫描 → 预览 → 处置 → 刷新 → 还原。
3. 观察是否有网络错误、超时、外部请求；可用 `Get-NetTCPConnection` 查看进程连接。
4. 记录所有连接目标；只应看到 `127.0.0.1` 回环（launcher 探测 `/api/meta` 与浏览器访问本地服务）。

**期望结果**

- 全程无外网依赖；本地 HTTP 可用；扫描/处置/还原正常；无遥测/更新检查阻塞启动。
- 断开网络不会导致 UI 卡死或安装失败。

**判定标准**

- 通过：步骤 2–4 全部成功，连接仅回环；不通过：出现外网请求、等待超时、必须联网才能启动。
- `docs/release-gate.md` #3 当前结论为“需人工”，本项不能因为代码审计无外部 URL 就直接判通过。

**自动化覆盖**

- 无自动化覆盖；代码审计只能作为辅助证据。**需人工执行**。

---

### P4 安装

**前置条件**

- 安装包；标准用户；目标目录可写；无旧版本占用。
- 记录安装前后 `%LOCALAPPDATA%\dupfind` 与 `%LOCALAPPDATA%\Programs\dupfind` 状态。

**操作步骤**

1. 双击安装包，观察向导；使用默认安装目录，完成安装。
2. 检查安装目录包含 `dupfind.exe`、`dupfind-cli.exe` 与 `_internal`。
3. 启动 GUI，确认端口与 `/api/meta`；运行 CLI `version`。
4. 完成一次最小扫描，确认报告目录写入 `%LOCALAPPDATA%\dupfind\reports`。

**期望结果**

- 安装成功、无 UAC；文件齐全；GUI/CLI 可启动；报告目录可写。
- 安装过程不修改用户已有报告/隔离区（首次安装除外）。

**判定标准**

- 通过：步骤 1–4 全部成功；不通过：安装失败、缺文件、启动失败、报告目录不可写。
- 若 SmartScreen 拦截，记录后按 P8 处理；P4 本身仍以“点击仍要运行后能否安装”判定。

**自动化覆盖**

- 已由 `packaging/smoke_packaged.py` 覆盖 `/VERYSILENT` 安装与文件检查（发布门禁脚本，非 pytest）；`docs/release-gate.md` #4 记录通过。
- 安装向导交互与首次启动：**需人工执行**。

---

### P5 升级

**前置条件**

- 已安装旧版本（如 0.1.x），并且有历史报告/隔离区数据。
- 新版安装包；若没有旧版包，本项只能人工准备。

**操作步骤**

1. 在旧版中完成一次扫描与处置，记录报告路径、隔离区文件。
2. 直接运行新版安装包，安装到同一目录；不要先卸载旧版。
3. 启动新版，确认版本号；加载旧报告、查看隔离区、还原一个文件。
4. 检查 `%LOCALAPPDATA%\dupfind` 下历史报告与隔离区记录是否保留。
5. 若使用 `packaging/smoke_packaged.py --previous <旧包>`，确认自动升级冒烟通过。

**期望结果**

- 旧版被替换，新版可启动；历史报告/隔离区可读，用户数据保留；升级不要求重新扫描才能查看旧结果。
- 旧版隔离区 marker/manifest 仍被识别；还原不丢文件。

**判定标准**

- 通过：步骤 2–4 全部成功；不通过：升级后数据丢失、旧报告无法加载、隔离区被当成陌生目录。
- 没有旧版包时 BLOCKED，不能只测“覆盖安装同版本”判通过。

**自动化覆盖**

- `packaging/smoke_packaged.py --previous` 可覆盖升级冒烟，但需要旧版安装包；`docs/release-gate.md` #5 有历史通过记录。
- 跨版本历史报告/隔离区的人工验证：**需人工执行**（除非 CI 保留旧包并执行脚本）。

---

### P6 卸载

**前置条件**

- 已安装 dupfind，且有一次扫描报告/隔离区记录。
- 记录 `%LOCALAPPDATA%\dupfind` 内容清单。

**操作步骤**

1. 通过控制面板「应用和功能」卸载 dupfind；在提示“是否同时删除扫描报告与隔离区记录？”时选择「否」。
2. 检查安装目录 `%LOCALAPPDATA%\Programs\dupfind` 是否删除。
3. 检查 `%LOCALAPPDATA%\dupfind` 是否保留（报告、隔离区、配置）。
4. 重新安装后确认历史数据仍可读。
5. 可选：静默卸载并确认默认保留用户数据。

**期望结果**

- 程序目录删除；用户数据保留（选择「否」时）；重新安装后历史报告/隔离区可用。
- 卸载不删除测试盘隔离区中的用户文件（除非用户明确选择删除数据）。

**判定标准**

- 通过：步骤 1–4 全部成功；不通过：卸载删除用户报告/隔离区、程序目录残留、无法重新安装。
- 若卸载向导没有“是否删除数据”提示，记录产品差异并判不通过（与 release-gate M5 不一致）。

**自动化覆盖**

- 已由 `packaging/smoke_packaged.py` 覆盖静默卸载与用户数据保留检查（发布门禁脚本，非 pytest）；`docs/release-gate.md` #6 记录通过。
- 卸载向导提示与“选择否”的交互：**需人工执行**。

---

### P7 单实例

**前置条件**

- 已安装 dupfind；默认端口 8123 未被其他 dupfind 占用（可被其他程序占用，用于测试端口偏移）。
- 浏览器可用。

**操作步骤**

1. 双击 `dupfind.exe`，等待页面打开；记录 URL/端口与进程。
2. 再次双击 `dupfind.exe`；观察是否在 1–2 秒内退出并复用已有页面，而不是启动第二个服务。
3. 检查任务管理器/`Get-NetTCPConnection`：只应有一个 dupfind 监听端口（除测试用的外部占用者）。
4. 可选：先用其他程序占用 8123，再双击两次；确认第一个实例起在 8124，第二次能发现 8124 并复用，不会起 8125 第二个实例。
5. 关闭页面/退出应用后重新启动，确认单实例恢复正常。

**期望结果**

- 第二次启动复用已有实例；浏览器打开同一 URL；无第二个服务监听。
- 8123 被占用时，端口扫描范围 8123–8142 仍能找到已有实例（本批修复的行为）。
- 不因端口偏移产生“双开”。

**判定标准**

- 通过：步骤 1–5 全部满足；不通过：出现两个 dupfind 进程/两个端口；第二次启动新开服务；复用页面 404/错误服务。
- 可选端口占用步骤需要能启动一个占用 8123 的本地服务；没有条件时至少执行步骤 1–3。

**自动化覆盖**

- 已由 `tests/test_launcher.py::test_find_running_port_scans_default_range`、`test_find_running_port_returns_none_after_full_scan`、`test_find_running_port_honours_pinned_port`、`test_find_running_port_pinned_port_reuses_instance`、`test_main_reuses_running_instance`、`test_main_starts_new_instance_when_none_running` 覆盖端口扫描、固定端口与复用（6 条）。
- 已由 `packaging/smoke_packaged.py` 覆盖打包后的单实例冒烟（发布门禁脚本）。
- 双击体验、浏览器复用与端口被外部占用：**需人工执行**。

---

### P8 SmartScreen

**前置条件**

- 未签名安装包（当前发布包未签名）；一台未将该安装包加入白名单的 Windows 10/11 机器。
- 记录安装包 SHA256 与签名状态（`Get-AuthenticodeSignature` 应为 `NotSigned`）。

**操作步骤**

1. 双击安装包；记录是否出现 SmartScreen 蓝色提示「Windows 已保护你的电脑」。
2. 点击「更多信息」→「仍要运行」；确认安装可继续。
3. 对 `dupfind.exe` 首次运行重复观察（若被拦截）。
4. 记录提示文案、是否可绕过、安装后是否正常启动。
5. 若机器未出现提示（SmartScreen 关闭/已有信誉），记录环境并标记“不适用”，不能据此认为已签名或已通过。

**期望结果**

- 未签名包在默认 SmartScreen 下会被拦截一次；用户可通过“更多信息 → 仍要运行”继续；安装/运行不崩溃。
- 发布说明必须告知用户该步骤；如购买代码签名证书，应更新本项与 release-gate。

**判定标准**

- 通过：步骤 1–3 行为可复现，且安装后正常；不通过：提示导致无法安装/运行，或实际已签名但 release-gate 仍写未签名。
- 未出现提示时 SKIP/不适用，不判“无 SmartScreen 问题”。

**自动化覆盖**

- 无自动化覆盖；`docs/release-gate.md` #8 明确为“需人工”。**需人工执行**。

---

## 5. 已知差距与开放项

> 以下是本次读代码与运行测试时确认的差距。它们不是“待办清单”式的猜测，而是会影响对应验收项判定的具体行为。发布前必须逐项决定：修复、降级验收口径，或书面接受。

### D1 首屏快捷位置与目录浏览（已解决 2026-11-30）

- 原差距：扫描页只有盘符快捷按钮（`quickRoots`）、「最近使用」和手输路径；`/api/browse` 后端已实现 volumes/places/directories/skip 标注，但前端没有调用。
- 现状：扫描页新增「浏览…」入口，面板首屏展示「盘符」与「常用位置」（桌面/下载/文档/图片/视频/音乐），可逐层进入子目录并选择当前文件夹；盘符根没有「上一级」，目录条目路径可直接回灌（`\\?\` 扩展前缀已在后端修复）。标「默认会跳过」的目录只提示、不禁止进入。
- 证据：`dupfind/web/static/js/scan.js`（`openBrowser`/`loadBrowse`/`renderBrowse`）、`dupfind/web/browse.py`（路径与 reparse point 处理）、`tests/test_m1_browse.py`（含盘符根与可浏览路径回归）。
- 影响：J1 可按 PLAN 的目录选择路径执行；仍需人工在浏览器确认体验。

### D2 逐组改选保留（keeper）已补齐（本批已解决，2026-11-30）

- 原差距：结果页只有全局「保留策略」（最短名称/最新修改），`results.js` 通过 `keepPathFor(group)` 计算 keeper，没有组内单选；后端 `/api/apply/preview` 虽支持 `items:[{groupId, keepPath}]`，前端却只传 `groupIds`。
- 现状（已修复）：左右对照视图的每个物理簇都有「保留这份」单选（`name="keeper-${group.id}"`），点选即写入 `state.keeperChoices`，预览载荷按 `items` 形状发送——改选过的组发 `{groupId, keepPath}`，未改选的组只发 `{groupId}`。证据行显示「已改选保留：<路径>」并提供「恢复全局策略」按钮；处置执行完毕后改选随之作废，避免还原后仍带着过期选择。可选性只读服务端 `canKeep`/`actionable`，不在前端重算保护规则。
- 证据：`dupfind/web/static/js/results.js`（`buildClusterBlock`、`keepPathFor`、`pruneUnselectable`）、`dupfind/web/static/js/disposal.js`（预览 `items` 组装）、`tests/test_m4_preview_reveal.py::test_preview_items_selects_explicit_keeper`、`test_apply_with_explicit_keeper_moves_the_other_cluster`。
- 影响：J3/U1 的“逐组改选保留”可完成。浏览器实测：改选后 `POST /api/apply/preview` 的 `items` 为 `[{groupId:1, keepPath:"D:\\demo\\b\\dup.txt"}, {groupId:2}]`。

### D3 Web 已改为消费后端默认隔离区（本批已解决，2026-11-30）

- 原差距：`state.js::trashForView()` 硬编码 `<盘符>:\_dupfind_trash`，Web 没有隔离区路径输入；后端 `app_paths.resolve_default_trash()` 在盘符根不可写时会回退到扫描根或 `%LOCALAPPDATA%\dupfind\trash\<盘符>`，CLI 使用该回退而 Web 不使用，导致「界面显示的路径」与「实际写入位置」分裂。
- 现状（已修复）：`GET /api/report` 新增顶层 `trash`（`string|null`）与 `trashError`（`string|null`）。后端 `recorded_trash` 先读报告 `scan.trash`，否则走 `default_trash_for` 的同盘回退；解析失败时视图仍返回 200，`trash=null` 并带原因。前端 `trashForView()` 直接读 `state.view.trash`（空串表示后端无法确定，不再自行拼路径），`trashErrorForView()` 供清空/隔离区面板显示原因。视图状态回填、apply 预览/执行、restore 预览统一走同一后端解析路径；`restore_trash_candidates` 把报告记录的隔离区也纳入候选。
- 证据：`dupfind/web/disposal.py::recorded_trash`、`report_trash`、`dupfind/web/server.py::_document_trash`、`_resolve_trash`、`dupfind/web/static/js/state.js::trashForView`/`trashErrorForView`、`tests/test_web_disposal.py::test_report_view_exposes_backend_resolved_trash`、`test_apply_preview_defaults_to_backend_trash`、`test_report_view_backfills_state_from_backend_default_trash`、`test_restore_preview_backfills_state_from_backend_default_trash`。
- 影响：标准用户扫 C: 的隔离区场景不再受盘符根不可写影响。仍需人工在 C: 场景重跑 J3/J4/J5 确认。

### D4 结果页已渲染保护字段并禁用不可处置组（本批已解决，2026-11-30）

- 原差距：`results.js::isDisposable(group)` 只检查 `capabilities.canApply`、处置状态、`status === "confirmed"`、`physicalCount >= 2`，不检查 `actionable`、`movableClusters`、`protectedFiles`、`blockReason`、`files[].protection`；结果页没有保护标签与原因，全受保护组仍显示复选框，点选后只能在预览阶段被跳过码拒绝。
- 现状（已修复）：`isDisposable` 追加 `actionable === false` 与 `movableClusters >= 1` 判定（旧视图无 `movableClusters` 时退回物理簇判断）。结果页消费 `protectedFiles`/`movableClusters`/`blockReason`/`clusterMeta[].protected`：组卡片渲染 `受保护 · N` 或 `全受保护` 标签、`blockReason` 副行与 `protect-note`；全受保护组的复选框 `disabled` 并带 `group-check-disabled`，`可节省` 显示 `—`；`buildSideBySide` 对不可处置组列出「组内文件（不会移动）」全量文件；`buildGroupFooter` 用 `blockReasonFor` 给出原因；`pruneUnselectable` 在每次渲染后清掉已不可选的勾选。前端只翻译服务端字段，不重算保护规则。
- 证据：`dupfind/web/static/js/results.js::isDisposable`/`protectedCount`/`isFullyProtected`/`blockReasonFor`/`protectionSources`/`protectionText`/`pruneUnselectable`、`tests/test_m4_report_meta.py::test_view_marks_unactionable_group_with_block_reason`、`test_can_keep_excludes_ordinary_clusters_when_protected_present`、`tests/test_m6_protection.py::test_view_marks_protection`。
- 影响：J7/U5 按 PLAN “受保护/隔离区副本不可选并说明原因”可判定通过。浏览器实测三类组：普通组可勾选且两簇可改选；混合组可勾选、受保护簇可保留而普通簇 disabled、显示 `受保护 · 1` 与 `受保护副本必须保留`；全受保护组复选框 disabled、显示 `全受保护`、无单选、footer「该组不可处置：…」、`可节省 —`。

### D5 预览弹窗已渲染逐组 keeper/removals（本批已解决，2026-11-30）

- 原差距：`/api/apply/preview` 返回 `groups[]`（逐组 keeper/removals/freed/skipped），`test_m4_preview_reveal.py::test_preview_lists_keeper_and_removals_per_group` 已覆盖；但 `disposal.js` 的预览弹窗只渲染聚合（组数/文件数/释放/目录/扩展名/跳过原因），逐组明细只在抽屉里。
- 现状（已修复）：预览弹窗新增「逐组明细（N）」区块，每组一个可展开的 `<details>`：头部显示组号、保留文件名、移走数量与释放量、跳过原因；展开后分「保留（N 个路径 · 同一份数据）」与「将移走（N 个文件）」两栏列出完整路径。数据全部来自预览响应，前端不重算。摘要行同时显示「逐组改选 N 组」。
- 证据：`dupfind/web/static/js/disposal.js`（`renderPreviewGroups` 及 `preview-group` 相关样式）、`dupfind/web/static/v02.css`（「预览逐组明细（M4 D5）」区块）、`tests/test_m4_preview_reveal.py::test_preview_lists_keeper_and_removals_per_group`。
- 影响：J3/U1 的“逐项核对”与“预览=执行”可判定通过；最终确认前即可逐组核对 removals。

### D6 大额处置要求输入 `DELETE`，PLAN 要求勾选「我已核对」（已决策：不做）

- 现状：`disposal.js` 在 `preview.requiresConfirmation` 时要求输入 `DELETE`；阈值是 >20 文件、>1 GiB 或 >=100 组。PLAN M4 明确“超过 20 文件或 1GiB 或 100 组要求勾选『我已核对』；不要求 DELETE（DELETE 只给不可逆清空）”。
- 影响：J3/U1/U2 的确认交互与 PLAN 不一致；用户可能把可还原的处置误认为不可逆操作。
- 证据：`dupfind/web/static/js/disposal.js` 第 185–200 行；`tests/test_negative_apply.py::test_apply_requires_confirm_for_hundred_groups`、`tests/test_web_disposal.py::test_apply_endpoint_requires_confirm_above_threshold` 覆盖服务端确认门禁。
- **决策（2026-11-30，用户确认）：保留输入 `DELETE` 的现状，不做修改。** 发布说明与验收记录按现状描述，不按 PLAN 的勾选口径判定失败。

### D7 清空 UI 使用 restore preview，不调用 `/api/empty/preview`，不带 fingerprint（已解决 2026-11-30）

- 原差距：`disposal.js::confirmEmpty` 用 `/api/restore/preview` 取事实，POST `/api/empty` 只发 `{trash, confirm:true}`，不带 fingerprint。
- 现状：清空确认改为调用 `/api/empty/preview`（文件数、可释放、批次、未登记文件计数），执行时携带 `fingerprint`；指纹不可用或缺失时**禁止清空**（契约不变量 6），只在锁内复核，不再依赖“restore preview + 后端复核”的降级。批次归属只认绝对盘符路径的 manifest report。
- 证据：`dupfind/web/static/js/disposal.js::confirmEmpty`、`tests/test_m3_trash_center.py::test_empty_preview_reports_unregistered_files`、`test_empty_preview_is_read_only`、`tests/test_negative_trash.py::test_empty_rejects_fingerprint_after_mtime_change`。

### D8 Web 还原已切到 restoreToken 链路（本批已解决，2026-11-30）

- 原问题：`disposal.js::confirmRestore` 发送 `{trash, reportPath, groupIds, onConflict, dryRun:false}`，没有 restoreToken；PLAN M3 的令牌约束（单次、预览后磁盘变化复核）在 Web 前端不生效。
- 现状（已修复）：预览拿到令牌后，执行只发送 `{trash, restoreId, restoreToken, groupIds}`；`trash` 取自 `token.trash.path`，`groupIds` 取自 `token.groupIds`，前端不再自行拼装执行参数。报告或隔离区在预览后变化时，后端返回 409 `restore_changed`/`report_changed`/`preview_required`（或 422 `trash_invalid`），前端提示可读原因并刷新结果、重新打开还原预览。
- 后端小扩展（契约兼容，不新增错误码）：
  - `GET /api/restore/preview` 新增 `restoreTokens: {skip, rename?}`——同一次预览对 safe 组签发 skip 令牌；存在冲突时**额外**签发 rename 令牌，使「保留两者」无需二次预览即可执行。
  - 令牌与 `manifestSignature` 只覆盖 safe 组（`groupIds - unsafeGroupIds`），避免 unsafe 组让整批 409；`preview.restoreToken` 仍指向主令牌（skip，或纯冲突批次的 rename）。
  - 只有冲突文件、`totalFiles==0` 的批次也签发令牌：隔离区指纹兜底选 `conflicts>0` 的桶。
- 证据：
  - 后端：`dupfind/web/server.py::_issue_restore_token`、`restore_preview`；`dupfind/web/disposal.py::_trash_fingerprint_payload`、`build_restore_preview`。
  - 前端：`dupfind/web/static/js/disposal.js` 的 `confirmRestore`（令牌选择 + `refreshRestoreButton` + `tokenHint`）、`startRestore`、`handleRestoreError`。
  - 测试：`tests/test_m3_trash_center.py::test_restore_token_covers_only_safe_groups`、`test_restore_preview_issues_rename_token_alongside_skip`、`test_restore_preview_skips_rename_token_without_conflicts`、`test_restore_preview_conflict_only_batch_issues_token`、`test_restore_preview_duplicate_with_conflicts_stays_idempotent`。
- 浏览器实测（D 盘真实文件系统）：处置一组 → 还原成功；制造同名冲突 → 「保留两者」生成 `<stem>.restored-N<ext>` 且原文件不变；预览后 CLI 改动隔离区 → 409 提示并刷新；从进度框打开还原预览再取消 → 进度框三个按钮完整恢复。

### D9 三条 strict xfail 缺陷已在本批修复（2026-11-30）

| 测试 | 修复前行为 | 契约/期望 | 现状 |
|---|---|---|---|
| `tests/test_negative_apply.py::test_apply_invalid_drive_trash_should_report_trash_invalid` | 无效盘符隔离区在 `/api/apply` 触发未处理 `OSError`，返回 500 | 422 `trash_invalid`，磁盘零变化 | 已在 `apply_start` 捕获 `OSError` 并转成 `trash_invalid`，计划放回；用例已转正 |
| `tests/test_negative_restore.py::test_token_restore_rejects_cross_drive_report_root` | 令牌还原路径不校验 `report.root` 与隔离区同盘，报告扫描根在另一块盘时仍还原 | 422 `trash_invalid`（契约 §14 第 22 条） | 令牌路径与 legacy 路径都补了盘符比较；用例已转正 |
| `tests/test_negative_restore.py::test_token_restore_rejects_mismatched_request_group_ids` | `_start_token_restore` 忽略请求体 `groupIds`，与令牌不一致仍按令牌执行并 200 | 409 `restore_changed`（契约 §6.2 第 2 条） | 执行端现在比对请求 `groupIds` 与令牌；用例已转正 |

- 影响：W7 跨盘、J4/U1 的还原安全已恢复；三条用例从 strict xfail 变为**正常通过的回归用例**，不再以“预期失败”出现在全量结果里。
- 记录：修复前三条用例确实是 strict xfail，不是悄悄删标记“变绿”；对应产品代码变更见 `dupfind/web/server.py`，提交说明中单独列出。

### D10 组卡没有「在资源管理器中显示」，只有「复制路径」（已解决 2026-11-30）

- 原差距：`/api/reveal` 已实现并有安全测试，但 `results.js` 只提供「复制路径」。
- 现状：文件行新增「打开所在文件夹」按钮，调用 `/api/reveal`（POST，路径必须在当前报告根下、不启动任意程序）；成功/失败都有 toast。
- 证据：`dupfind/web/static/js/results.js::revealFile`、`tests/test_m4_preview_reveal.py` 各安全用例。

### D11 扫描取消、可移动盘、junction、无权限目录缺少完整 E2E

- 扫描取消：`tests/test_negative_gate_api.py::test_scan_cancel_unknown_task_returns_404` 只测未知任务；`tests/test_coverage.py::test_unprocessed_when_cancelled_during_verify` 测覆盖账，不是浏览器取消按钮到 partial 落盘全链路。J8 **需人工执行**。
- 可移动盘：`tests/test_app_paths.py` 覆盖路径逻辑，`tests/test_web_disposal.py::test_volumes_lists_only_local_drives_quickly` 覆盖卷列表；真实 removable 拔插 W7 **需人工执行**。
- junction：`tests/test_restore.py`/`test_safety_cache.py` 覆盖逻辑，但测试在无法创建 junction 时 SKIP；W3 **需人工执行**。
- 无权限目录：`tests/test_scan_acceptance.py::test_case_07_access_denied_directory_counted` 在管理员/ACL 不生效时 SKIP；W8 **需人工执行**。
- 8.3 短名用例：`tests/test_web_disposal.py::test_trash_lock_canonicalizes_short_names` 在未启用 8.3 短名的卷上会 skip（例如 F 盘 basetemp）；默认 `%TEMP%` 所在卷启用时正常通过。发布矩阵应记录 skip 原因，不能改为通过。

### D12 v0.2.1 项不纳入本矩阵

- 缩略图/灯箱、Pillow 依赖、CSV 注入（PLAN 标注 v0.2.1 的范围）在 v0.2 源码中未实现；当前没有 CSV 导出接口，也没有 `/api/thumb`。本矩阵不写“已验证”，也不把缺少功能当失败；发布 v0.2 时应明确这些不在范围内。

### D13 release-gate 文档与版本号已对齐（本批已解决）

- `docs/release-gate.md` 的 §2 命令、门禁结果与遗留已更新为 `0.2.0`；`pyproject.toml`、`dupfind/__init__.py`、`packaging/build.ps1`、`packaging/dupfind.iss` 与本文件一致。
- 历史构建的 `dupfind-0.2.0-setup.exe`（22.6 MB）及 `0.2.0 --previous 0.1.1` 升级冒烟曾通过，详见 release-gate §3 与 §5；当前工作区 `dist\installer\` 只剩 `dupfind-0.1.0-setup.exe`，重跑 P 系列前需先重建 0.2.0 安装包。

### D14 单文件操作（组内部分处置）已实现（2026-12-01）

- 需求：一组 3 个相同文件时，用户可能只想移走其中 1 份、保留 2 份；此前 Web 只能整组处置。
- 现状：
  - 计划层：`PlanGroup.removals` 本就是显式路径列表，单文件操作不需要改令牌形状；`/api/apply/preview` 的 `items[]` 新增 `removePaths`，`plan_group(remove_paths=...)` 只移走勾选的**完整物理簇**。旧令牌（整组 `removals`）天然兼容，`test_legacy_token_from_before_partial_support_still_validates` 覆盖。
  - 服务端强制校验（`_select_removal_clusters`）：组外路径 / 保留项 / 受保护副本 / 隔离区副本 / 硬链接拆半 / 空选择 → 422 `config_invalid`；令牌与实际文件集合不一致、执行层判定变化 → 409 `plan_changed`。不新增错误码。
  - 预览即执行：令牌绑定实际待移动路径集合，`plan_from_token` 逐路径重建并要求集合相等。
  - 部分处置的组执行后停在 `partial`（`PlannedGroup.complete` + `_has_leftover_copies` 按磁盘复核），直到剩余副本被处置完才升级为 `handled`。
  - 前端：`results.js` 移走列每簇一个「移走」复选框（硬链接整簇联动，勾任一成员即整簇），组头显示「保留 X · 将移走 N / 保留 M」；默认整组全选，取消全部勾选即把该组移出清单。`disposal.js` 预览发 `removePaths`，抽屉标注「只移走勾选的副本」。受保护 / 隔离区 / 不稳定的簇禁用勾选，原因来自 `clusterMeta`。
- 证据：`tests/test_web_partial.py`（18 例：部分处置、全选拒绝、跨组、保留项、受保护、拆半硬链接、令牌篡改、含隔离区副本的整组令牌、旧令牌兼容）、`dupfind/apply.py::_select_removal_clusters`/`_has_leftover_copies`、`dupfind/web/plan.py::plan_from_token`、`dupfind/web/static/js/results.js`。
- 影响：U1/U2 的「按需处置部分副本」可判定通过；仍需浏览器人工核对一次多副本组的勾选与预览数字。

---

## 6. 测试覆盖索引（便于评审抽查）

| 测试文件 | 主要覆盖的验收项 |
|---|---|
| `tests/test_scan_acceptance.py` | J1/J2/W5/W8；扫描确认、改名副本、只读、权限拒绝 |
| `tests/test_apply_acceptance.py` | J3/U1/U2；规格第 10 节 apply 侧验收（9/10/11/12） |
| `tests/test_apply_state.py` | J3；apply 与忽略清单、处置状态、中途停止的集成行为 |
| `tests/test_coverage.py` | J2/J8；覆盖账分区、快速模式、取消/遍历不完整 |
| `tests/test_m1_browse.py` | J1；`/api/browse` 后端与路径规约（前端已接，D1 已解决） |
| `tests/test_m1_exclusions.py` | J1/J8；M1-1 排除分类码与进度聚合、M1-3 报告 `scan.options` 快照 |
| `tests/test_ignore.py` | J1；目录忽略清单的子树匹配、校验与持久化 |
| `tests/test_filetypes.py` | J1；文件类型分类（用户/程序/代码/配置），默认视图只展示用户文件 |
| `tests/test_fixture_builder.py` | 测试骨架自检；不依赖 `dupfind` 实现 |
| `tests/test_web_state.py` | J1/J3/J4；视图状态、扫描覆盖、执行后刷新保持 |
| `tests/test_web_disposal.py` | J3/J4/J5/U1/U2/U3/U4；预览/执行/还原/清空/24h/阈值 |
| `tests/test_web_plan.py` | J3/U1/U2/U4；100 组、计划令牌、partial、忽略/状态变化 |
| `tests/test_web_gate.py` | J6/U2；Host/Origin/客户端头门禁、预置计划存储与 TTL |
| `tests/test_view_judgement.py` | U5；目录级判定缓存（`PathJudgement`）与逐文件判定等价、按目录只算一次 |
| `tests/test_report_filter.py` | J1/J3；视图与处置共用的聚簇、可节省空间、忽略目录过滤 |
| `tests/test_report_state.py` | J3/J4；报告处置状态文件、身份校验、manifest 兜底与还原同步 |
| `tests/test_m4_preview_reveal.py` | J3/U1/U2/U5/D10；逐组 keeper、显式 keeper、reveal |
| `tests/test_m4_report_meta.py` | J3/J7/U5；视图 clusters/保护/汇总/fingerprint |
| `tests/test_m4_consistency.py` | J3/U1/U2；预览→执行端到端一致性（批量上限、指纹漂移、混合批次） |
| `tests/test_web_partial.py` | J3/U1/U2；单文件操作（组内部分处置）：勾选绑定、部分/全选/跨组/保留项/受保护/拆半硬链接、令牌篡改、含隔离区副本的整组令牌、旧令牌兼容 |
| `tests/test_m6_protection.py` | J7/U5；软/硬保护、程序数据、无 override |
| `tests/test_p0_regressions.py` | J7/W2/W4；保护绕过、硬链接、长路径冲突 |
| `tests/test_negative_apply.py` | J3/J5/J6/U2/U3/U4；损坏报告、partial、过期、100 组、只读/占用、无效 trash（含 D9 回归） |
| `tests/test_negative_gate_api.py` | J6/P1；Host/Origin/客户端头、非法 JSON、取消未知任务 |
| `tests/test_negative_restore.py` | J4/J5/U1；restore token、冲突、篡改、跨盘（含 D9 回归） |
| `tests/test_negative_trash.py` | J5；marker/manifest/truncated/fingerprint/busy |
| `tests/test_m3_trash_center.py` | J4/J5；隔离区中心、empty preview/token/legacy |
| `tests/test_m3_trash_inspect.py` | J5；inspection、批次、truncated |
| `tests/test_restore.py` | J4/J5/W3/W4/W5/W6；还原/清空、junction、长路径、只读、占用 |
| `tests/test_hardlink_acceptance.py` | W2；硬链接 |
| `tests/test_safety_cache.py` | W3；canonical/junction |
| `tests/test_report_snapshot.py` | J6/U3/U4；24h/partial/能力位 |
| `tests/test_launcher.py` | P7；单实例/端口扫描 |
| `tests/test_app_paths.py` | J5/W7/P7；数据目录、隔离区同盘/回退/跨卷、quit |
| `tests/test_contracts.py` | U3/J5/J7；指纹、令牌、24h、错误码、保护摘要 |
| `packaging/smoke_packaged.py` | P1/P2/P4/P5/P6/P7；安装/升级/卸载/无 Python/单实例（发布门禁脚本，非 pytest） |

---

## 7. 结果记录与签字

每个验收项执行后填写下表；FAIL/SKIP/BLOCKED 必须写清差距编号或环境原因。发布评审只接受带证据的 PASS。

| 项 | 结果（PASS/FAIL/SKIP/BLOCKED） | 执行人 | 日期 | 证据路径/截图 | 备注（差距编号） |
|---|---|---|---|---|---|
| J1 |  |  |  |  |  |
| J2 |  |  |  |  |  |
| J3 |  |  |  |  |  |
| J4 |  |  |  |  |  |
| J5 |  |  |  |  |  |
| J6 |  |  |  |  |  |
| J7 |  |  |  |  |  |
| J8 |  |  |  |  |  |
| W1 |  |  |  |  |  |
| W2 |  |  |  |  |  |
| W3 |  |  |  |  |  |
| W4 |  |  |  |  |  |
| W5 |  |  |  |  |  |
| W6 |  |  |  |  |  |
| W7 |  |  |  |  |  |
| W8 |  |  |  |  |  |
| U1 |  |  |  |  |  |
| U2 |  |  |  |  |  |
| U3 |  |  |  |  |  |
| U4 |  |  |  |  |  |
| U5 |  |  |  |  |  |
| P1 |  |  |  |  |  |
| P2 |  |  |  |  |  |
| P3 |  |  |  |  |  |
| P4 |  |  |  |  |  |
| P5 |  |  |  |  |  |
| P6 |  |  |  |  |  |
| P7 |  |  |  |  |  |
| P8 |  |  |  |  |  |

**发布签字前必须回答**

1. D1/D2/D3/D4/D5/D7/D8/D10 已解决（2026-11-30，见各节）；D6 已决策不做（保留输入 DELETE 的现状）。仍未解决的项必须在发布说明中降级写清。
2. D9 三条缺陷已在本批修复并转正；发布说明中无需再列为已知限制。
3. 标准用户扫 C: 的隔离区路径（D3）已改为 Web 消费后端默认隔离区（含同盘回退）；自动化已覆盖，仍需重跑 J3/J4/J5 的 C: 场景做人工确认。
4. 手工项中的 SKIP/BLOCKED（尤其 W3/W7/W8、P3、P8）是否已有替代证据？没有替代证据的 SKIP 不得计入通过率。
