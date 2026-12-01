# dupfind v0.2 测试基座迁移审计

> 审计日期：2026-11-30
> 审计对象：`F:/AIWORKSPACE/work/dupfind/.claude/worktrees/inspiring-lamarr-1cb76f`
> 审计方式：只读静态审查 + 一次全量 pytest 收集与执行。未修改 `dupfind/`、`tests/`、`conftest.py`、`web_fixtures.py`、`harness.py`、`report_fixtures.py` 的任何内容；本文件是唯一新增产物。
> 解释器：`F:/AIWORKSPACE/work/dupfind/.venv/Scripts/python.exe`
>
> **后续更新（2026-11-30，master `ad7be0c`）**：当前 34 个 `test_*.py`、收集 **926 条**、全量 925 passed + 1 skipped（未启用 8.3 短名的卷上 skip 一条）。相比审计快照，新增 `tests/test_view_judgement.py`（非 Web，7 条）与 `tests/test_m4_consistency.py`（Web，21 条）。正文的 §1–§4 已按当前规模与行号重写；§5 的问题本身**依然存在**（未修复），只有引用行号已同步。引用规模时仍以 `pytest --collect-only` 为准。
>
> **后续更新（2026-12-01）**：§5.1–§5.5 的测试卫生遗留已全部修复，改动只在 `tests/` 与本文档，详见 §6.2。修复后全量仍为 926 条、全绿；仓库根 `.dupfind-cache` 运行前后不变。§5 正文保留为问题记录，行号与结论不再代表当前代码。
>
> **后续更新（2026-12-01，CLI 默认核对方式改为按内容核对）**：收集 **933 条**（+7：`test_scan_acceptance.py` 新增互斥用例 1 条，`test_web_state.py` 新增 3 条，`test_coverage.py` 新增硬链接 shared 组与 `--no-hash` 压制回归 2 条，另有 1 条既有用例拆分/补充）。本机默认 basetemp（C 盘，启用 8.3 短名）全量 **933 passed、0 skipped**；F 盘 basetemp 下 `test_trash_lock_canonicalizes_short_names` 仍会 skip，与本次改动无关。`test_scan_acceptance.py` 的用例 4 改为「默认按内容 + `--fast` 不确认 + `--content-only` 兼容」一条，并新增互斥用例，`scan` 调用点由 11 处变为 13 处，行号已同步；`dupfind/cli.py` 因新增 `--fast` 与来源判断整体后移，§5 的 `--cache` 行号同步为 `:153` / `:196`。`dupfind/verify.py` 补出「采样桶只剩 1 个代表时，硬链接簇仍报 shared 组」，并把同一修复覆盖到全量哈希分支；`dupfind/pipeline.py` 让 `--no-hash` 压过 `content_only`；`test_coverage.py` 行号随之后移（`CliRunner` 498 → 532）。

> **后续更新（2026-12-01，合并隔离区冲突序号校验分支）**：收集 **949 条**、**36 个** `test_*.py`，全量 **949 passed、0 skipped**（默认 basetemp）。相比 933 条新增 `tests/test_restore_conflict_identity.py`（12 条，校验 `.dupfind-N` 后缀与 manifest 记录的 `conflictIndex` 一致）；`tests/test_coverage.py` 增至 28 条。`tests/test_port_probe.py`（4 条，Windows 独占端口探测）在 933 条那一版就已存在，本表原先漏列，现已补上。
>
> **后续更新（2026-12-01，合入基准目录、单文件操作、报告历史、状态手工兜底四个分支）**：收集 **1029 条**、**39 个** `test_*.py`，全量 **1028 passed + 1 skipped**（默认 basetemp）。相比 949 条新增 `tests/test_reference.py`（基准目录 `[reference]`）、`tests/test_web_partial.py`（组内单文件处置）、`tests/test_web_report_history.py`（报告历史 / 删除），`tests/test_web_state.py` 扩充（状态手工兜底：忽略与恢复为待处理）。唯一 skip 是 `tests/test_web_report_history.py::test_delete_rejects_symlink_file`（`pytest.skip` 于第 433 行附近）：本机未开启创建符号链接的权限，用例无法构造符号链接故跳过；开启该权限的机器上应为 1029 passed。下文以 **1029 条**为当前基线。

## 0. 结论摘要

- `tests/` 下共 39 个 `test_*.py`，pytest 收集 **1029 条用例**；全量执行 **1028 passed + 1 skipped**（2026-12-01 合入四个功能分支后实测，默认 basetemp）；skip 的是 `tests/test_web_report_history.py::test_delete_rejects_symlink_file`（本机未开启创建符号链接的权限）；在未启用 8.3 短名的卷上以 F 盘 basetemp 运行会额外 skip `tests/test_web_disposal.py::test_trash_lock_canonicalizes_short_names`。审计当时的 881 passed 是历史快照。
- Web（HTTP）测试文件 **17 个**，统一基座覆盖 **17/17**：13 个只用 `tests/conftest.py` 的 `web_client` 夹具，3 个只用 `tests/web_fixtures.py` 的 `make_web_client`（`test_app_paths.py`、`test_report_snapshot.py`、`test_web_gate.py`），`test_negative_apply.py` 两者都用；**整文件漏迁 0 个**。相比审计时的 14 个，新增了 `test_reference.py`、`test_web_partial.py`、`test_web_report_history.py` 三个 Web 文件。
- 仅 **1 处**绕过工厂直接构造 `TestClient`，是受控例外：`tests/test_negative_gate_api.py` 故意缺客户端头的负向对照（详见 §5.5）。原先需要 `raise_server_exceptions=False` 的那处已改回 `make_web_client(app, raise_server_exceptions=False)`。
- 共享 app 工厂 `tests/web_fixtures.py:make_app()` 统一把报告目录、忽略清单、空 `Config()` 与哈希缓存钉在 `tmp_path`；`grep -rn "ScanTaskManager(" tests/` 现在只剩工厂内部一处。
- 测试自身**没有**使用相对路径、`dupfind-reports/`、`.pytest-tmp-*`、`tmpdir`、`mkdtemp` 或 `TemporaryDirectory` 落盘；所有文件操作都走 pytest `tmp_path` 或其派生夹具。
- 但仍有 **5 类测试卫生遗留**：工作目录 `.dupfind-cache`、工作目录配置与忽略清单、固定端口 8123、宿主默认隔离区只读探测、直接 `TestClient` 的工厂参数缺口。它们不影响 `base_url` 迁移结论，影响的是"完全隔离、可并行"（详见 §5；**已于 2026-12-01 全部修复**，见 §6.2）。

## 1. 审计口径

- **统一基座**：`tests/web_fixtures.py:11-18` 定义的 `WEB_BASE_URL = "http://127.0.0.1:8123"`、`WEB_CLIENT_HEADERS = {"X-Dupfind-Client": "web"}` 与 `make_web_client(app)`；以及 `tests/conftest.py:44-50` 把它包装成 pytest 夹具 `web_client`（工厂函数，测试内调用 `web_client(app)`）。
- **Web 测试文件**：文件内构造 FastAPI 应用并通过 `TestClient` 发 HTTP 请求。只 import `dupfind.web.*` 纯函数、不发 HTTP 的文件不计入 Web 测试文件，但单独标注。
- **固定临时目录**：相对路径、仓库内固定目录（`dupfind-reports/`、`.pytest-tmp-*`、`.pytest_tmp_*`）、或写入进程工作目录（pytest 从仓库根启动时即 worktree 根）。测试使用 pytest `tmp_path` 的，视为合格。
- **统计口径**：文件数按 `tests/test_*.py` 计；用例数按 `pytest --collect-only` 的参数化展开结果计。

## 2. 统一基座实现

```python
# tests/web_fixtures.py
WEB_BASE_URL = "http://127.0.0.1:8123"
WEB_CLIENT_HEADERS = {"X-Dupfind-Client": "web"}

def make_web_client(app: FastAPI, **kwargs: Any) -> TestClient:
    """浏览器等价客户端；kwargs 透传给 TestClient（如关闭异常抛出）。"""
    kwargs.setdefault("base_url", WEB_BASE_URL)
    kwargs.setdefault("headers", WEB_CLIENT_HEADERS)
    return TestClient(app, **kwargs)

def make_scan_manager(report_dir, tmp_path, *, config=None, cache_path=None) -> ScanTaskManager:
    """空配置 + 显式缓存路径，全部落在 tmp_path。"""

def make_app(tmp_path, *, report_dir=None, config=None, ignore_path=None,
             cache_path=None, bind_host="127.0.0.1") -> FastAPI:
    """报告目录、忽略清单、配置与缓存全部落在 tmp_path。"""
```

`make_app()` 把 `ScanTaskManager` 的 `config` 固定为空 `Config()`、`cache_path` 固定为 `tmp_path/hash-cache.json`，并给 `create_app` 传 `ignore_path=tmp_path/dupfind-ignore.json`，因此不读取进程工作目录的 `dupfind.toml` / `dupfind-ignore.json`，也不写 `.dupfind-cache`（2026-12-01 起）。

```python
# tests/conftest.py:44-50
@pytest.fixture
def web_client():
    """返回 TestClient 工厂；Host 与客户端标识必须和浏览器一致，门禁才放行。"""
    from web_fixtures import make_web_client

    with ExitStack() as stack:
        yield lambda app: stack.enter_context(make_web_client(app))
```

两种入口语义一致：Host/Origin 门禁看到的是 loopback 基址与 `X-Dupfind-Client: web`。`web_client` 额外负责在用例结束时关闭客户端（`ExitStack`）。`tests/conftest.py:11-15` 把 `tests/` 加入 `sys.path`，因此测试函数内可 `from web_fixtures import make_web_client`。

## 3. 统计

### 3.1 Web 基座覆盖

> 下表为**审计时快照**（32 文件 / 881 条）。当前规模见 §0 与 §4，Web 文件数 17、总收集 1029 条。

| 指标 | 数量 | 说明 |
|---|---:|---|
| Web（HTTP）测试文件 | 13 | 见 §4 |
| 已用统一基座（文件口径） | 13 | `web_client` 夹具 10 个；`make_web_client` 3 个 |
| 未用统一基座 | 0 | 没有整文件漏迁 |
| 直接构造 `TestClient` | 2 个文件、2 处 | 均受控例外，见 §5.5 |
| Web 文件内收集用例 | 351 | `web_client` 路径 297 条；`make_web_client` 路径 54 条 |
| 非 Web 文件 | 19 | 见 §3.2 |
| 非 Web 文件收集用例 | 529 | |
| 合计 | 32 个文件、881 条用例 | |

### 3.2 非 Web 文件分类与不需要统一基座的原因

| 分类 | 文件数 | 文件 | 为什么不需要 Web 基座 |
|---|---:|---|---|
| CLI 黑盒（子进程） | 3 | `test_scan_acceptance.py`、`test_apply_acceptance.py`、`test_hardlink_acceptance.py` | 通过 `tests/conftest.py` 的 `cli` 夹具与 `tests/harness.py` 跑真实 CLI 子进程，不经过 FastAPI，不构造 `TestClient`；已有统一 CLI 入口（`harness.discover_cli`）。 |
| 纯函数 / 契约 / 领域层 | 14 | `test_apply_state.py`、`test_contracts.py`、`test_coverage.py`、`test_filetypes.py`、`test_fixture_builder.py`、`test_ignore.py`、`test_launcher.py`、`test_m3_trash_inspect.py`、`test_p0_regressions.py`、`test_report_filter.py`、`test_report_state.py`、`test_restore.py`、`test_safety_cache.py`、`test_view_judgement.py` | 直接调用领域函数或进程内 `typer.testing.CliRunner`，无 HTTP 栈；`TestClient` 的 Host/Origin/客户端头门禁不参与这些路径。 |
| Web 层纯函数（无 HTTP） | 3 | `test_m1_exclusions.py`、`test_m4_report_meta.py`、`test_m6_protection.py` | 只 import `dupfind.web.report_view`、`dupfind.web.report_snapshot`、`dupfind.web.plan`、`dupfind.web.server._prepared_options` 等纯函数做断言，不创建 app、不发请求；统一基座不适用。 |

## 4. 逐文件审计表

> 下表是**审计时快照**（2026-11-30，行号与结论对应当时的代码）。2026-12-01 起 Web 构造已收敛到 `web_fixtures.make_app()`，§5 所列 CWD 依赖均已消除，详见 §6.2。

图例："基座用法"列出夹具或工厂的调用行；"固定临时目录"只记录测试自身或其间接产品默认值造成的固定目录、相对路径、工作目录写入。所有文件均未使用 `tmpdir`、`mkdtemp`、`TemporaryDirectory`。

| 文件（收集用例数） | 是否 Web | 基座用法 | 固定临时目录 / 工作目录问题 | 结论 |
|---|---|---|---|---|
| `test_app_paths.py`（12） | 部分是：3 个 `/api/quit` HTTP 用例；其余为路径与启动器纯逻辑 | `make_web_client`：导入 121、140、156；使用 130、147、163 | 路径用例全部 `tmp_path`；`LOCALAPPDATA` 被 `monkeypatch` 到 `tmp_path`（16-18）。注意：88 行把真实 HTTP 服务固定在 127.0.0.1:8123 | 统一基座（HTTP 部分）；固定端口见 §5.3 |
| `test_apply_acceptance.py`（4） | 否，CLI 黑盒 | 不适用：`cli` 夹具 + `harness.scan` / `harness.apply_report` | 用例路径全部 `tmp_path`；但 CLI 默认缓存、配置、忽略清单从工作目录解析（见 §5.1、§5.2）。`scan` 调用在 36 行 | 不适用；有 CWD 间接写入 |
| `test_apply_state.py`（11） | 否，领域纯函数 | 不适用 | 无，全部 `tmp_path` | 不适用 |
| `test_contracts.py`（176） | 否，契约层 | 不适用 | 无，全部 `tmp_path`；`F:\...` 等只作为契约字符串样本，不落盘 | 不适用 |
| `test_coverage.py`（28） | 否，pipeline 纯函数 + 进程内 CLI | 不适用 | 无，全部 `tmp_path`；pipeline 显式 `cache_path=None`（52、206、287、348）。注意：532 行 `CliRunner` 跑 `scan` 未禁缓存（现为 596-608 行附近，见 §5.1 处置） | 不适用；有 CWD 间接写入 |
| `test_filetypes.py`（10） | 否，纯函数 | 不适用 | 无文件系统操作 | 不适用 |
| `test_fixture_builder.py`（8） | 否，夹具自测 | 不适用 | 无，全部 `tmp_path` | 不适用 |
| `test_hardlink_acceptance.py`（1） | 否，CLI 黑盒 | 不适用：`cli` 夹具 + `harness.scan` | 用例路径 `tmp_path`；`scan` 调用在 41 行，CLI 默认缓存写工作目录（§5.1） | 不适用；有 CWD 间接写入 |
| `test_ignore.py`（18） | 否，纯函数 + 进程内 CLI | 不适用 | 无，全部 `tmp_path`；143-150 只调用 `_load_ignore`，不跑扫描 | 不适用 |
| `test_launcher.py`（7） | 否，启动器逻辑 | 不适用 | 无文件系统操作；HTTP 探测全部被 `monkeypatch` | 不适用 |
| `test_m1_browse.py`（14） | 是（`/api/browse`；另有 `browse` 纯函数用例） | `web_client` 夹具：135-145 | 无，全部 `tmp_path`；`ignore_path` 显式落到 `tmp_path`（143） | 统一基座 |
| `test_m1_exclusions.py`（25） | 否 HTTP；引用 `dupfind.web.report_view.build_view` 纯函数 | 不适用：无 `TestClient` | 无，全部 `tmp_path`；pipeline `cache_path=None`（93、163、199、267） | 不适用（Web 层纯函数） |
| `test_m3_trash_center.py`（30） | 是 | `web_client` 夹具：48-58 | 无固定目录；但 119 的默认隔离区按报告盘符派生，会只读探测宿主 `<盘符>:\_dupfind_trash`（§5.4） | 统一基座；轻微宿主依赖 |
| `test_m3_trash_inspect.py`（14） | 否，restore/inspect 纯函数 | 不适用 | 无，全部 `tmp_path` | 不适用 |
| `test_m4_consistency.py`（21） | 是（`/api/apply/preview` → `/api/apply` 端到端） | `web_client` 夹具：75-76（`_make_app` 在 63-73）；autouse 隔离默认隔离区：80-89 | 无，全部 `tmp_path` | 统一基座（本批新增） |
| `test_m4_preview_reveal.py`（13） | 是 | `web_client` 夹具：48-58 | 无，全部 `tmp_path`；99 行有一处冗余 `create_app` 导入（`noqa`，无害） | 统一基座 |
| `test_m4_report_meta.py`（12） | 否 HTTP；引用 `report_view` / `report_snapshot` 纯函数 | 不适用 | 无，全部 `tmp_path` | 不适用（Web 层纯函数） |
| `test_m6_protection.py`（36） | 否 HTTP；保护策略纯函数 + `web.plan` 令牌纯函数 + `server._prepared_options` | 不适用 | 无，全部 `tmp_path`；608 只用 `tempfile.gettempdir()` 拼路径做纯函数判定，不创建文件。注意：670 行进程内 `scan` 若执行到哈希阶段会写工作目录缓存 | 不适用；有 CWD 间接写入风险 |
| `test_negative_apply.py`（34） | 是 | `web_client` 夹具：48-59。另有 717 直接构造 `TestClient`（参数齐全） | 无，全部 `tmp_path`；autouse 把 `default_trash_for` 钉到 `tmp_path`（63-68） | 统一基座；受控例外 §5.5 |
| `test_negative_gate_api.py`（34） | 是 | `web_client` 夹具：45-47。另有 123 直接构造裸 `TestClient`（故意缺客户端头） | 无，全部 `tmp_path` | 统一基座；受控例外 §5.5 |
| `test_negative_restore.py`（32） | 是 | `web_client` 夹具：69-79 | 无，全部 `tmp_path`；`default_trash_for` 钉到 `tmp_path`（82-90） | 统一基座 |
| `test_negative_trash.py`（32） | 是 | `web_client` 夹具：35-46 | 无，全部 `tmp_path` | 统一基座 |
| `test_p0_regressions.py`（51） | 否，领域与安全纯函数 | 不适用 | 无，全部 `tmp_path` | 不适用 |
| `test_port_probe.py`（4） | 否，端口探测纯函数（Windows 专有，非 Windows 上整文件 skip） | 不适用：只调用 `dupfind.web.__main__.port_available` | 无文件系统写入；`bind` 到 `127.0.0.1:0` 由内核分配端口 | 不适用（本表原先漏列，现补） |
| `test_report_filter.py`（13） | 否，纯函数 | 不适用 | 无文件系统操作 | 不适用 |
| `test_report_snapshot.py`（13） | 是（2 个 HTTP 用例）+ 纯函数 | `make_web_client`：导入 142、169；使用 159、190 | 无，全部 `tmp_path` | 统一基座 |
| `test_report_state.py`（19） | 否，纯函数 | 不适用 | 无，全部 `tmp_path` | 不适用 |
| `test_restore.py`（88） | 否，restore 纯函数 | 不适用 | 无固定目录；1238、1672、1690、1709 用 `monkeypatch.chdir(tmp_path)` 验证相对路径拒绝，pytest 自动恢复 CWD | 不适用 |
| `test_restore_conflict_identity.py`（12） | 否，restore 校验纯函数 | 不适用：直接构造 manifest 与隔离区目录 | 无，全部 `tmp_path`；`pytestmark` 在非 Windows 上整文件 skip | 不适用（本批新增） |
| `test_safety_cache.py`（3） | 否，安全与缓存纯函数 | 不适用 | 无，全部 `tmp_path`；39-46 在 `tmp_path` 内建 junction | 不适用 |
| `test_scan_acceptance.py`（10） | 否，CLI 黑盒 | 不适用：`cli` 夹具 + `harness.scan` | 用例路径全部 `tmp_path`；13 处 `scan` 调用均未传 `--cache` / `--config` / `--ignore-file`，CLI 默认值从工作目录解析（§5.1、§5.2） | 不适用；有 CWD 间接写入 |
| `test_view_judgement.py`（7） | 否，纯函数 | 不适用：无 `TestClient` | 无，全部 `tmp_path`；用 `subprocess` 起 CLI 做等价对照 | 不适用（本批新增） |
| `test_web_disposal.py`（75） | 是 | `web_client` 夹具：140-147；autouse 隔离默认隔离区：150-172 | 无固定目录；`default_trash_for` 钉到 `tmp_path`（150-172）。注意：146 行 `create_app` 未传 `ignore_path`，默认落到工作目录（当前用例不调用 `/api/ignore`，属潜在问题） | 统一基座；轻微遗留 §5.2 |
| `test_web_gate.py`（29） | 是 | `make_web_client`：导入 83、187、211；使用 90、195、223 | 无，全部 `tmp_path` | 统一基座 |
| `test_web_plan.py`（35） | 是 | `web_client` 夹具：448-458；622、652 直接在用例参数里用 `web_client` | 无，全部 `tmp_path`；`default_trash_for` 钉到 `tmp_path`（462-466） | 统一基座 |
| `test_web_state.py`（18） | 是 | `web_client` 夹具：44-55 | 用例路径全部 `tmp_path`；但 145-190（`test_scan_payload_defaults_to_content_mode`、`test_scan_payload_explicit_fast_mode_keeps_name_filtering`）与 394-424（`test_scan_task_exposes_coverage_when_finished`）的真实扫描会写工作目录 `.dupfind-cache`（§5.1） | 统一基座；见 §5.1 |

## 5. 发现的问题与证据

### 5.1 工作目录写入：仓库根 `.dupfind-cache`

**证据**：审计时 worktree 根存在 `.dupfind-cache`（审计运行前 1,940,471 字节，运行后 1,952,137 字节，2026-11-30 10:32 更新）；内容包含 5310 行指向 `pytest-of-...` 临时目录的缓存路径。该文件被 `.gitignore:10` 忽略，所以 `git status` 看不到，但会跨运行、跨会话累积。

**来源链 1：CLI 黑盒与进程内 CLI**

- `tests/harness.py:26` 定义 `WORKSPACE_ROOT`；`discover_cli` 默认以仓库根为 root（115），所有候选 CLI 的 cwd 都是 root（125-155）；`DupfindCli.run` 用该 cwd 启动子进程（66-84）。
- `tests/harness.py:190-200` 的 `scan()` 只传扫描根与 `--out`，不传 `--cache` / `--no-cache`。
- 产品默认：`dupfind/cli.py:153` `--cache` 默认 `.dupfind-cache`；`dupfind/cli.py:196` 用 `Path(os.path.abspath(cache))`，按进程 CWD（仓库根）解析。
- 触发点：`tests/test_scan_acceptance.py:95、118、132、146、156、164、177、188、201、215、255、275、291`；`tests/test_apply_acceptance.py:36`；`tests/test_hardlink_acceptance.py:41`；`tests/test_coverage.py:532`（`CliRunner` 进程内）；`tests/test_m6_protection.py:670`（若执行到哈希阶段）。

**来源链 2：Web 测试中的真实扫描**

- `tests/test_web_state.py:44-55` 的 `ScanTaskManager(tmp_path / "reports")` 未传 `cache_path`。
- `dupfind/web/tasks.py:144` 的默认值是 `Path(os.path.abspath(".dupfind-cache"))`，在 pytest 进程 CWD（仓库根）解析。
- `tests/test_web_state.py:394-424` 的 `test_scan_task_exposes_coverage_when_finished` POST `/api/scan` 且 `noHash=False`；`tests/test_web_state.py:145-179` 的 `test_scan_payload_defaults_to_content_mode` 与 `test_scan_payload_explicit_fast_mode_keeps_name_filtering` 同样走真实扫描（`_scan_task` 未传 `cache_path`）。`dupfind/pipeline.py:208-224` 会 `cache.load()` / `cache.save()`，于是写入仓库根。

**影响**：缓存跨运行共享并随扫描规模增长；并行测试会话写同一文件；理论上同路径、同大小、同 mtime 时会复用旧摘要。已用 `.gitignore` 遮蔽，不污染 git 状态，但污染工作区且不完全可复现。

**建议**：CLI 侧在 `harness.scan` 统一追加 `--no-cache`，或传 `--cache <tmp_path>/hash-cache.json`；Web 侧所有 `ScanTaskManager` 构造显式传 `cache_path=tmp_path / "hash-cache.json"`（当前唯一直接触发者是 `test_web_state.py:50`，但建议 22 处构造统一加，见 §6.2）。

**处置**：✅ 2026-12-01 已修复。`harness.scan` / `apply_report` 统一追加 `--no-cache`；Web 侧全部 `ScanTaskManager` 构造收敛到 `web_fixtures.make_scan_manager`，`cache_path` 固定为 `tmp_path / "hash-cache.json"`。复验后仓库根 `.dupfind-cache` 的大小与 mtime 均不变。

### 5.2 工作目录依赖：`dupfind.toml` 与 `dupfind-ignore.json`

- 产品默认：`dupfind/config.py:184-188` 的 `load_config(None)` 读取 `Path.cwd() / "dupfind.toml"`；`dupfind/ignore.py:37-39` 的 `default_ignore_path()` 返回 `Path.cwd() / "dupfind-ignore.json"`，`:110-117` 在文件不存在时退回空清单。
- CLI：`dupfind/cli.py:52-54` 的 `_load_settings`、`:68-79` 的 `_load_ignore`；`:127-130`、`:140` 的 `--ignore-file` / `--config` 默认空字符串；`tests/harness.py:190-211` 的 `scan()` / `apply_report()` 都不传这两个选项。
- Web：`dupfind/web/tasks.py:283-287` 的 `_load_web_config()` 同样读 CWD 的 `dupfind.toml`；所有 Web fixture 的 `ScanTaskManager` 都未传 `config=...`（构造行号见 §4）。
- `dupfind/web/server.py:541`：`create_app` 未传 `ignore_path` 时使用 `default_ignore_path()`（CWD）；`tests/test_web_disposal.py:146` 属于这种情况。当前该文件不调用 `/api/ignore`，属潜在问题。
- **风险**：仓库根若存在 `dupfind.toml` / `dupfind-ignore.json`（`.gitignore:12-13` 说明它们可能出现在开发者的工作区），CLI 黑盒与 Web 测试的行为会悄悄变化（排除目录、大小阈值、线程数、忽略目录），在干净检出上绿、在开发机上红，或反之。当前 worktree 根没有这两个文件，所以本次全量通过。
- **建议**：CLI 测试显式传 `--config <tmp>/dupfind.toml` 与 `--ignore-file <tmp>/dupfind-ignore.json`（或 `--no-ignore`）；Web fixture 显式传 `config=Config()` 与 `ignore_path=tmp_path / "dupfind-ignore.json"`。
- **处置**：✅ 2026-12-01 已修复。`harness.isolation_flags()` 在输出/报告目录旁写空 `dupfind.toml` 与空忽略清单，并把 `--config` / `--ignore-file` 注入所有 CLI 调用；Web 侧 `make_app` / `make_scan_manager` 显式传 `config=Config()` 与 `ignore_path=tmp_path / "dupfind-ignore.json"`。已用仓库根放置敌意 `dupfind.toml`（`minSize="1GB"`）与敌意 `dupfind-ignore.json` 做反向验证，全量仍 926 passed（当时基线；现为 1029 条收集 / 1028 passed + 1 skipped）。

### 5.3 固定端口 8123

- `tests/test_app_paths.py:88`：`http.server.HTTPServer(("127.0.0.1", 8123), _Handler)`（用例 `test_launcher_ignores_foreign_service_on_default_port`，70 行起）。
- 若本机已有 dupfind 或其他程序占用 8123，bind 直接抛 `OSError`，用例错误；并行测试会话也会互抢。
- **建议**：改为绑定端口 0，用 `server.server_address[1]` 取实际端口再调用 `launcher._is_dupfind`。本批只审计，不修改既有测试。
- **处置**：✅ 2026-12-01 已修复，`test_launcher_ignores_foreign_service_on_default_port` 改为 `HTTPServer(("127.0.0.1", 0), ...)` + `server.server_address[1]`。

### 5.4 宿主默认隔离区只读探测

- `tests/test_m3_trash_center.py:119` 的 `GET /api/trash?reportPath=...` 未提供 `trash`；`dupfind/web/disposal.py:1495` 的 `default_trash_for` 按报告盘符派生 `<盘符>:\_dupfind_trash`，若宿主该目录存在，`trash_center` 会执行 `inspect_trash` 只读扫描。
- 断言只验证路径以 `_dupfind_trash` 结尾，不会因内容失败，但扫描大隔离区会拖慢用例，且结果受宿主历史状态影响。
- 对比：`test_negative_apply.py:63-68`、`test_negative_restore.py:82-90`、`test_web_disposal.py:150-172`、`test_web_plan.py:462-466`、`test_m4_consistency.py:80-89` 已用 autouse `monkeypatch` 把 `default_trash_for` 钉到 `tmp_path`。
- **建议**：为该文件补同样的 autouse 隔离。（✅ 2026-12-01 已补，见 §6.2）

### 5.5 直接构造 `TestClient` 的受控例外（原两处，2026-12-01 起一处）

| 位置 | 构造参数 | 是否满足基座语义 | 原因 | 后续 |
|---|---|---|---|---|
| `tests/test_negative_apply.py:717-722` | `base_url=WEB_BASE_URL`、`headers=WEB_CLIENT_HEADERS`、`raise_server_exceptions=False` | 是，Host 与客户端头齐全 | 需要关闭 `TestClient` 的异常抛出，保证 500 类回归也能被断言（无效盘符隔离区用例已修复并转正，见 D9）。`make_web_client` 已支持 `**kwargs` 透传该参数 | ✅ 2026-12-01 已改为 `make_web_client(app, raise_server_exceptions=False)` |
| `tests/test_negative_gate_api.py:123` | `TestClient(app, base_url=WEB_BASE_URL)`，无客户端头 | 是，故意缺失 | 负向对照：证明 `DELETE` 缺 `X-Dupfind-Client` 时门禁先于路由返回 403，而不是 405 | 保留为负向用例（有意为之，工厂透传仍会补上默认头，故不走工厂）；`base_url` 已改为从 `web_fixtures` 导入 |

除 `tests/web_fixtures.py` 的 `make_web_client` 与上表保留的一处外，`tests/` 下没有其他 `TestClient` 构造；未发现"普通正向用例直接构造 `TestClient` 且漏 `base_url` 或漏客户端头"的情况。

### 5.6 说明项（非问题）

- `tests/test_restore.py:1238、1672、1690、1709` 使用 `monkeypatch.chdir(tmp_path)` 验证相对路径拒绝；目录在 `tmp_path` 内，pytest 自动恢复 CWD。
- `tests/test_m6_protection.py:608` 用 `tempfile.gettempdir()` 拼路径，仅做纯函数判定，不创建文件。
- `tests/test_m3_trash_center.py:190、302` 已把硬编码 `"C"` 改为 `tmp_path.drive`，消除换盘符失败（本批已修）。
- `.pytest-tmp-*/`、`.pytest_tmp_*/`（`.gitignore:17-19`）是发布门禁 `--basetemp` 的约定（`docs/release-gate.md:39`、`F:/AIWORKSPACE/work/dupfind_md/IMPLEMENTATION-PLAN.md:48`），不是测试代码创建的目录。
- 审计期间工作区出现 `.readme-scan/`（含 `report.json` 与两个 PDF），无任何测试引用；其 `report.json` 的 `scan.root` 指向本 worktree、开始时间 10:32:02，疑似并行会话的 README 手工验证产物，不计入测试基座结论。

## 6. 「273 迁移回归」结论与后续迁移清单

### 6.1 结论

- **统一基座目标已满足**：14/14 个 Web（HTTP）测试文件都使用 `base_url=http://127.0.0.1:8123` + `X-Dupfind-Client: web`；**仍未使用统一基座的测试文件为 0 个**。
- **回归规模已超过历史基线**：原 273 条是 master `878ab12` 的历史规模；当前收集 **1029 条**（2026-12-01 合入四个功能分支后实测；`ad7be0c` 时为 926 条，合入隔离区冲突序号校验分支后为 949 条），全量 1028 passed + 1 skipped（skip 为 `test_delete_rejects_symlink_file`，本机无符号链接权限；F 盘 basetemp 下会再多 skip 一条 8.3 短名用例）。3 条历史 strict xfail 已在本批修复并转正（修复前确为预期失败，不是删除标记“变绿”）：
  - `tests/test_negative_apply.py` `test_apply_invalid_drive_trash_should_report_trash_invalid` — 无效盘符隔离区改报 422 `trash_invalid`
  - `tests/test_negative_restore.py` `test_token_restore_rejects_cross_drive_report_root` — 执行层补盘符比较
  - `tests/test_negative_restore.py` `test_token_restore_rejects_mismatched_request_group_ids` — 执行端比对请求 `groupIds`
- **未达成的是"完全隔离"，不是 `base_url` 迁移**：§5.1-§5.4 的工作目录缓存、工作目录配置、固定端口、宿主默认隔离区属于下一批测试卫生任务；§5.5 的两处直接构造是受控例外，不影响"所有 Web 正向用例走统一基座"的判定。（2026-12-01 补记：这批卫生任务已完成，见 §6.2。）
- 本文件无法验证 273 条旧用例的逐条映射（旧基线不在本 worktree 工作区），但可以确认迁移后的基座覆盖面与回归规模均达标，且当前全量全绿。

### 6.2 后续迁移清单（按优先级）

> 以下动作均只改 `tests/`（第 8 行例外，需要改 `docs/release-gate.md`，不在本批授权范围）。
>
> **后续更新（2026-12-01）**：第 1–7 行已全部落地，改动只涉及 `tests/`；全量 `pytest` 当时为 926 条、全绿（现为 1029 条），且运行前后仓库根 `.dupfind-cache` 的大小与 mtime 均未变化（1,849,478 字节 / 2026-11-30 10:52:25）。为验证隔离确实生效，曾在仓库根临时放入敌意 `dupfind.toml`（`minSize = "1GB"`、`threads = 1`）与 `dupfind-ignore.json`（忽略 `F:\AIWORKSPACE\work`）后重跑，结果不变；验证后已删除这两个文件。

| 状态 | 优先级 | 动作 | 涉及文件与行号 | 验收标准 |
|---|---|---|---|---|
| ✅ 已完成 | P1 | CLI `scan` 统一禁缓存，`apply` 不涉及缓存 | `tests/harness.py`：新增 `isolation_flags()` / `write_isolation_files()`，`scan()` 追加 `--no-cache`，`scan()` / `apply_report()` 追加 `--config` / `--ignore-file`（落在报告/输出所在目录）；进程内 CLI 调用 `tests/test_coverage.py::test_cli_scan_maps_coverage_error_to_report_exit_code`、`tests/test_m6_protection.py::test_cli_scan_maps_protection_contract_error_to_usage` 复用同一组参数 | 全量运行前后仓库根 `.dupfind-cache` 不再增长（实测未变化） |
| ✅ 已完成 | P1 | 所有 Web `ScanTaskManager` 显式传 `cache_path=tmp_path / "hash-cache.json"` | `tests/web_fixtures.py` 新增 `make_scan_manager()` / `make_app()`；原 23 处构造全部收敛到工厂（含 `tests/test_web_disposal.py::test_volumes_lists_only_local_drives_quickly`），`grep -rn "ScanTaskManager(" tests/` 只剩 `web_fixtures.py` 一处 | HTTP 扫描不再写工作目录 |
| ✅ 已完成 | P1 | 显式隔离配置与忽略清单 | `make_app()` 统一传 `ignore_path=tmp_path/"dupfind-ignore.json"`、`config=Config()`（空配置，不读 CWD 的 `dupfind.toml`）；`tests/test_web_disposal.py` 的 `create_app` 也改走工厂，不再落到 CWD 默认值 | 仓库根存在 `dupfind.toml` / `dupfind-ignore.json` 时用例结果不变（已用敌意配置实测） |
| ✅ 已完成 | P2 | `make_web_client` 支持关键字透传 | `tests/web_fixtures.py:make_web_client(app, **kwargs)`（`base_url` / `headers` 仍默认基座值）；`tests/test_negative_apply.py::test_apply_invalid_drive_trash_should_report_trash_invalid` 改用 `make_web_client(app, raise_server_exceptions=False)` | 该回归用例改用工厂后仍通过 |
| ✅ 已完成 | P2 | 固定端口改临时端口 | `tests/test_app_paths.py::test_launcher_ignores_foreign_service_on_default_port` 绑 `("127.0.0.1", 0)`，用 `server.server_address[1]` 取实际端口 | 本机 8123 被占用时用例仍通过 |
| ✅ 已完成 | P2 | 隔离 `test_m3_trash_center` 的默认隔离区 | `tests/test_m3_trash_center.py` 新增 autouse `_isolated_default_trash`，同时替换 `dupfind.web.disposal` / `dupfind.web.server` / `dupfind.report_state._default_trash`，目标为 `tmp_path / "_dupfind_trash"`（保留后缀以兼容既有断言） | 不读取宿主 `<盘符>:\_dupfind_trash` |
| ✅ 已完成 | P3 | 合并重复的 Web app fixture | 14 个 Web 测试文件的应用构造统一走 `tests/web_fixtures.py` 的 `make_app()`：11 个文件的 `client` / `app` fixture 收敛过去，`test_app_paths.py` / `test_report_snapshot.py` / `test_web_gate.py` 的内联构造也改走工厂 | 新 Web 用例默认全部落在 `tmp_path` |
| ⏸ 不适用 | P3 | 文档化 `--basetemp` 约定 | `docs/release-gate.md:39`、`F:/AIWORKSPACE/work/dupfind_md/IMPLEMENTATION-PLAN.md:48` | 门禁与本地命令一致；该项需修改本批范围外的文件，留给发布门禁批次 |

## 7. 审计命令与证据

```text
# 1) 收集（只读）
F:/AIWORKSPACE/work/dupfind/.venv/Scripts/python.exe -m pytest tests --collect-only -q -p no:cacheprovider
# 审计当时结果：881 tests collected（收口后；首次为 880）
# 当前（ad7be0c）结果：926 tests collected
# 2026-12-01 合并三个分支后：949 tests collected（36 个 test_*.py）
# 2026-12-01 合入四个功能分支后：1029 tests collected（39 个 test_*.py）

# 2) 全量执行（唯一 basetemp）
F:/AIWORKSPACE/work/dupfind/.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp=<唯一目录>
# 审计当时结果：881 passed in 40.91s，退出码 0（默认 basetemp；F 盘 basetemp 下 880 passed + 1 skipped）
# 当前（ad7be0c，F 盘 basetemp）：925 passed + 1 skipped

# 3) 基座使用面
grep -rn "TestClient\|web_client\|make_web_client\|base_url\|X-Dupfind-Client" tests/*.py

# 4) 固定目录与旧临时夹具排查
grep -rn "tmpdir\|tempfile\|mkdtemp\|TemporaryDirectory\|getcwd\|chdir\|dupfind-reports\|pytest-tmp" tests/*.py

# 5) 工作目录产物证据
ls -la .dupfind-cache
grep -c "pytest-of" .dupfind-cache   # 5310
```

- 全量执行用的是系统临时目录下的唯一 `--basetemp`；发布门禁建议按 `IMPLEMENTATION-PLAN.md:48` 改用仓库盘上的唯一目录，以避免 `%TEMP%` 被软保护误判。本次在系统临时目录下同样全绿，说明当前用例对 `%TEMP%` 的敏感度已较低，但约定仍应统一。
- 审计过程新建的唯一文件是本文件；`tests/`、`dupfind/` 与各夹具文件均未改动。运行测试会更新 `.dupfind-cache`（产品运行时产物，已被 `.gitignore` 忽略），这正是 §5.1 要记录的问题。

### 7.1 修复后复验（2026-12-01）

```text
F:/AIWORKSPACE/work/dupfind/.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider
# 926 passed in 39.11s（2026-12-01 修复后复验）
# 949 passed in 37.44s（2026-12-01 合并隔离区冲突序号校验分支后）
# 1028 passed, 1 skipped in 43.19s（2026-12-01 合入四个功能分支后；skip 为符号链接权限）

F:/AIWORKSPACE/work/dupfind/.venv/Scripts/python.exe -m ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
# All checks passed!

stat -c '%s %y' .dupfind-cache
# 运行前：1849478 2026-11-30 10:52:25.684780700 +0800
# 运行后：1849478 2026-11-30 10:52:25.684780700 +0800（未变化）
```

- 复验时未传 `--basetemp`，用的是 pytest 默认临时目录；F 盘 basetemp 下会额外 skip 一条 8.3 短名用例（`test_trash_lock_canonicalizes_short_names`，该卷未启用短名）。当前 1029 条在默认 basetemp 下表现为 `1028 passed + 1 skipped`（skip 为 `test_delete_rejects_symlink_file`，本机未开启符号链接权限），F 盘 basetemp 下为 `1027 passed + 2 skipped`；开启符号链接权限后应为全量 `1029 passed`。
- 运行后 `.dupfind-cache` 的大小与 mtime 均未变化，§5.1 的 CWD 写入已消除。
