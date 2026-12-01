# dupfind v0.2 发布门禁记录

> 执行日期：2026-11-30 ｜ 机器：Windows 11 Pro 10.0.26300 ｜ 执行账户：**标准用户（非管理员）**
> 结论：安装包可构建、可安装、可升级、可卸载；无 Python 环境可运行；单实例通过（本批修复了一处缺陷）。
> 当批发布产物为 **`dist\installer\dupfind-0.2.0-setup.exe`**（22.6 MB），安装/卸载与 0.1.1 → 0.2.0 升级冒烟均通过。**该产物不在仓库里**（`dist\` 被 `.gitignore` 忽略），当前主工作区 `dist\installer\` 只剩 `dupfind-0.1.0-setup.exe`，重发前需按 §2 重建。
> 断网与 SmartScreen 两项无法在本环境自动判定，已列为**需人工执行**。

本文档记录「安装包发布门禁」的可复现命令、自动化结果与人工清单。任何一项状态变化都应更新本文件。

---

## 1. 构建环境

| 组件 | 版本 / 路径 | 说明 |
|---|---|---|
| Windows | 11 Pro 10.0.26300 | x64 |
| Python | 3.12（仓库 venv：`F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe`） | 打包用解释器 |
| PyInstaller | 6.22.3 | onedir，两个入口：`dupfind.exe` / `dupfind-cli.exe` |
| Inno Setup | 6（`%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`） | 安装脚本 `packaging/dupfind.iss` |
| 安装范围 | `%LOCALAPPDATA%\Programs\dupfind` | `PrivilegesRequired=lowest`，不触发 UAC |
| 代码签名 | **未签名**（`Get-AuthenticodeSignature` → `NotSigned`） | 首次运行会触发 SmartScreen，见 §4 |

当前会话 `IsInRole(Administrator)` 为 `False`：以下所有安装、运行、卸载、升级操作都在**标准用户**下完成。

## 2. 构建与冒烟命令

在仓库根（worktree 或主仓库）执行：

```powershell
# 一条龙：测试 → ruff → PyInstaller → CLI 冒烟 → Inno Setup → 安装/升级/卸载冒烟
powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -Python F:\AIWORKSPACE\work\dupfind\.venv\Scripts\python.exe
```

`build.ps1` 的 `-Python` 参数用于 worktree / 外部虚拟环境；省略时仍默认使用仓库根的 `.venv\Scripts\python.exe`。
需要跳过测试或冒烟时用 `-SkipTests` / `-SkipSmoke`。

分步命令（与 build.ps1 等价）：

```powershell
& $Python -m pytest -q --basetemp="$Root\.pytest-tmp-build"
& $Python -m ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
& $Python -m PyInstaller packaging\dupfind.spec --noconfirm --distpath dist --workpath build\pyinstaller
& "C:\Users\<用户>\AppData\Local\Programs\Inno Setup 6\ISCC.exe" packaging\dupfind.iss /DAppVersion=0.2.0
& $Python packaging\smoke_packaged.py dist\installer\dupfind-0.2.0-setup.exe
```

升级冒烟（用上一版安装包作为 `--previous`）：

```powershell
& $Python packaging\smoke_packaged.py dist\installer\dupfind-0.2.0-setup.exe --previous dist\installer\dupfind-0.1.0-setup.exe
```

> 上一版安装包：当前工作区 `dist\installer\` 里只有 `dupfind-0.1.0-setup.exe`，0.1.1 已不在。升级冒烟因此只能用 0.1.0 作 `--previous`；如果要复现当批的 0.1.1 → 0.2.0 记录，需先把 0.1.1 安装包放回该目录。

产物：

| 产物 | 路径 |
|---|---|
| 免安装目录 | `dist\dupfind\`（`dupfind.exe`、`dupfind-cli.exe`、`_internal\`） |
| 安装包 | `dist\installer\dupfind-0.2.0-setup.exe`（22.6 MB，需重建） |

## 3. 门禁结果

| # | 门禁项 | 自动化 | 结果 | 证据 / 说明 |
|---|---|---|---|---|
| 1 | 标准用户、无管理员可安装 | 是 | **通过** | `PrivilegesRequired=lowest`；当前会话非管理员，静默安装 rc=0 |
| 2 | 无 Python 环境可运行 | 是 | **通过** | 仅保留 `C:\Windows\System32` 的 PATH 下，`dupfind-cli.exe version` rc=0；GUI 版 `/api/meta` 200 |
| 3 | 断网可运行 | 部分 | **需人工** | 代码审计：运行时只有 `127.0.0.1` 的本地 HTTP（`launcher.py` 探测 `/api/meta`），无外部 URL、无遥测；仍需在断网机器完成一次「扫描 → 预览 → 处置」，见 §4 |
| 4 | 安装 | 是 | **通过** | `smoke_packaged.py`：`/VERYSILENT /DIR=<隔离目录>` rc=0，安装目录含两个 exe |
| 5 | 升级 | 是 | **通过** | 先装 0.1.1 → 写入 `%LOCALAPPDATA%\dupfind\upgrade-marker.txt` → 装 0.2.0 到同一目录；CLI/服务正常（`dupfind 0.2.0，报告格式 v1`），用户数据标记保留 |
| 6 | 卸载 | 是 | **通过** | 静默卸载 rc=0，安装目录被删除；`%LOCALAPPDATA%\dupfind` 按提示保留（静默默认「否」） |
| 7 | 单实例 | 是 | **通过（本批修复）** | 默认端口：第二次启动 0.7 s 内退出并复用 8123；**修复前** 8123 被占时实例起在 8124，第二次双击发现不了，会再起 8125 第二个服务。修复见 `dupfind/launcher.py::find_running_port`，回归见 `tests/test_launcher.py` |
| 8 | SmartScreen | 否 | **需人工** | 安装包与 exe 均未签名；首次运行预期出现「Windows 已保护你的电脑」→「更多信息」→「仍要运行」。发布前建议购买代码签名证书；无证书时必须在发布说明中告知用户 |

安装包冒烟脚本 `packaging/smoke_packaged.py` 现在自动覆盖：#4 #5 #6 #2 #7。默认运行会在临时目录完成全部动作，不污染用户真实的 `%LOCALAPPDATA%\dupfind`。

## 4. 需人工执行的检查

以下步骤需要在**目标用户的真实机器**上执行，执行后在表格中签字/记录：

| # | 检查 | 前置条件 | 操作步骤 | 期望结果 | 判定 |
|---|---|---|---|---|---|
| M1 | 断网启动与闭环 | 拔网线/关闭 Wi-Fi；未安装 Python | 安装 → 双击 `dupfind` → 选一个含重复文件的小目录扫描 → 预览 → 执行 → 刷新 → 还原 | 全程无网络错误；`/api/meta` 可达；文件实际移动与还原 | 通过 / 失败 |
| M2 | SmartScreen 提示 | 未签名安装包 | 双击安装包，记录是否出现蓝色提示；点「更多信息 → 仍要运行」 | 安装可继续，无崩溃 | 通过 / 失败 |
| M3 | 浏览器打开 | 默认浏览器可用 | 双击 `dupfind.exe` 两次 | 只打开一个页面；第二次在 1–2 s 内复用已有实例 | 通过 / 失败 |
| M4 | 无 Python 的干净机器 | 从未装过 Python 的 Windows 10/11 | 安装 → CLI `dupfind-cli version` → GUI 启动 | 两条命令都成功 | 通过 / 失败 |
| M5 | 卸载保留数据 | 已有一次扫描/还原记录 | 控制面板卸载 → 提示「是否同时删除扫描报告与隔离区记录？」选「否」 | 程序目录删除；`%LOCALAPPDATA%\dupfind` 保留 | 通过 / 失败 |
| M6 | 升级跨版本 | 已装旧版并有历史报告 | 直接运行新版安装包 | 旧版被替换；历史报告与隔离区仍可读 | 通过 / 失败 |

## 5. 本批修复与遗留

### 已修复

1. **单实例在端口偏移时失效**（`dupfind/launcher.py`）
   - 旧行为：只探测 `DUPFIND_PORT`/8123。8123 被其他程序占用时第一个实例起在 8124，第二次双击探测 8123 失败，又启动一个服务（实测 8125 同时响应）。
   - 新行为：未显式设置 `DUPFIND_PORT` 时扫描 `8123–8142` 端口段，发现 dupfind 即打开浏览器并退出；冒烟/自动化仍可用 `DUPFIND_PORT` 固定探测目标。
   - 回归：`tests/test_launcher.py`（7 条）。
2. **`build.ps1` 支持外部解释器**：新增 `-Python` 参数；ruff 改为 `python -m ruff`；pytest 固定 `--basetemp` 到仓库盘，避免 `%TEMP%` 被软保护误判。
3. **冒烟脚本增强**（`packaging/smoke_packaged.py`）：无 Python PATH 检查、单实例检查、`--previous` 升级检查、卸载后用户数据保留检查。
4. **两处测试硬编码盘符**（`tests/test_m3_trash_center.py`）：`trash/"C"` 在 F: 盘运行时目录不存在，改为取 `tmp_path.drive`。
5. **`dupfind-web --help` 崩溃**（`dupfind/web/__main__.py`）：argparse 把帮助文本里的 `%LOCALAPPDATA%` 当格式符，`--help` 直接抛 `ValueError`。已改为 `%%LOCALAPPDATA%%`，回归见 `tests/test_launcher.py::test_web_main_help_renders_literal_percent`。
6. **端口探测改用独占绑定**（`dupfind/web/__main__.py::port_available`，2026-12-01）
   - 旧做法：先设 `SO_REUSEADDR` 再 `bind()`。Windows 的该选项允许两个 socket 绑定同一地址（双方都设置时），uvicorn 起服务正是这样绑的，于是探测返回「可用」而端口实际被占用——`select_port()` 与 `launcher.py` 的单实例检测都会失效。
   - 实测复现（Windows 11）：占用方 `SO_REUSEADDR + listen` 后，旧探测 `bind` 成功；同一端口改用 `SO_EXCLUSIVEADDRUSE` 探测返回 `WinError 10048`。
   - 新做法：`getattr(socket, "SO_EXCLUSIVEADDRUSE", None)` 做平台分支，Windows 上在 `bind()` **之前**设置独占选项，且**不**设 `SO_REUSEADDR`（两者同设会抛 `WinError 10022`）；其他平台没有该常量，退回 `SO_REUSEADDR`（Unix 上它只允许跨 TIME_WAIT 复用，不会放行第二个活动监听者）。探测 socket 用 `with` 关闭，不残留占用（随后 uvicorn 风格的 `SO_REUSEADDR` 绑定仍成功）。
   - 同步修改：`packaging/smoke_packaged.py::_free_port` 原用 `SO_REUSEADDR` 找空闲端口，会把已被 dupfind 占用的端口误判为空闲、让冒烟连到本机已有实例；一并改为独占探测。
   - 回归：`tests/test_port_probe.py`（4 条：REUSEADDR 占用方、普通监听方、空闲端口、探测后不占端口）。修复前 `test_port_available_rejects_port_shared_via_reuseaddr` 失败，修复后全通过。

### 版本统一与最终构建

- `dupfind/__init__.py`、`pyproject.toml`、`packaging/build.ps1`、`packaging/dupfind.iss` 已统一为 `0.2.0`。
- 当批构建（2026-11-30）：全量 `881 passed`（0 skipped）、ruff 全绿后，PyInstaller + Inno Setup 产出 `dupfind-0.2.0-setup.exe`（22.6 MB）；`build.ps1` 内置冒烟四项（安装 / 无 Python 运行 / 单实例 / 卸载）通过；升级冒烟 `0.2.0 --previous 0.1.1` 通过。当前仓库测试已扩到 **1029 条收集 / 1028 passed + 1 skipped**（2026-12-01 合入基准目录、单文件操作、报告历史、状态手工兜底四个分支后实测，见 README 测试基线；skip 为 `tests/test_web_report_history.py::test_delete_rejects_symlink_file`，本机未开启符号链接权限），重建安装包时应以新数字为准。
- 当批 `dist\installer` 下保留 `0.1.0` / `0.1.1` 两份旧包用于升级对照；**当前工作区只剩 `0.1.0`**，0.1.1 已丢失。

### 遗留（发布前需拍板）

- **代码签名**：未签名，SmartScreen 会拦截一次。无证书时发布说明必须写清操作步骤。
- **升级冒烟需要两个版本安装包**：CI 中应保留上一版产物，或用 `--previous` 指定；没有旧包时升级项只能人工确认。
  - **2026-12-01 进展**：`.github/workflows/ci.yml` 新增独立 `package` job，构建安装包并上传 `dupfind-installer-<版本>` artifact；并从最新 GitHub Release 取上一版包跑 `smoke_packaged.py --previous`。仓库尚无 Release 时会打印 `::notice` 明确跳过（不静默通过）。**该 CI 配置未在真实 runner 上验证**；要真正启用升级验证，需先发布一个旧版本 Release。

> 端口探测的 `SO_REUSEADDR` 假阳性已修复，见 §5 已修复第 6 条。
