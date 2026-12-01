# 类型检查基线（mypy）与收紧路径

> 日期：2026-12-01 ｜ 基线：`master@d40a905` + 本批改动

## 现状

`pyproject.toml` 已加入 `[tool.mypy]`，CI 与 pre-commit 都跑 `mypy dupfind`。

初始扫描结果：**26 个错误，分布在 10 个文件**（43 个源文件），全部是类型注解
层面的问题，没有暴露运行时缺陷。低于「> 50 就上 `ignore_errors` 排除清单」的
阈值，因此本批**选择直接修掉全部 26 处，让 `mypy dupfind` 真正全绿**，而不是
建立一份排除清单再慢慢还债。修改均为 1–3 行的注解/`cast`/局部变量重命名，
不改变任何运行行为，回归 926 passed（当时基线；2026-12-01 合入四个功能分支后为 1029 条收集 / 1028 passed + 1 skipped，`mypy dupfind` 仍为 43 个源文件全绿）。

### 已修复的错误分布（供追溯）

| 类型 | 数量 | 代表位置 |
|---|---|---|
| `[attr-defined]` object 缺属性（`IO` 句柄被推断成 `object`） | 9 | `trash.py` `_reserve` 返回类型 |
| `[arg-type]` 实参类型不匹配 | 7 | `trash.py` marker、`report.py` `_require`、`disposal.py` `_path_key` |
| `[assignment]` 赋值类型不兼容 | 5 | `contracts.py` 可选值、`verify.py` 可选依赖、`browse.py` `parent` |
| `[call-overload]` `print`/`int` 重载 | 3 | `console.py` `**kwargs`、`cli.py` `int(object)` |
| `[exit-return]` `__exit__` 返回 `bool` | 2 | `console.py`、`trash.py` |
| `[union-attr]` / `[return-value]` | 2 | `server.py` `last()` 调用两次、`models.py` `identity` |

关键修正思路：

- 可选依赖（`blake3`）显式注解为 `Any`，因为两个分支绑定的是不同对象（模块 / `None`）。
- `_reserve` 返回 `IO[str]` 而不是 `object`，后续 `write`/`flush`/`fileno` 才有类型。
- `__exit__` 返回 `Literal[False]`，符合「绝不吞异常」的语义。

## 当前启用的严格项

```toml
[tool.mypy]
python_version = "3.11"
files = ["dupfind"]
warn_unused_ignores = true
warn_redundant_casts = true
warn_unused_configs = true
no_implicit_optional = true
check_untyped_defs = true
strict_equality = true
```

**刻意没有开 `strict = true`**。已量测：打开 `disallow-untyped-defs` 会新增约 22
处错误（多为未注解的测试辅助函数与 `_new_hasher()` 之类），`disallow-incomplete-defs`
约 20 处，`warn-return-any` 约 8 处。这些需要逐个补注解，属于独立的一轮工作，
不应和本次护栏搭建混在一起。

## 收紧路径（后续按需推进）

1. 先给 `dupfind` 内所有函数补全参数/返回注解，再开
   `disallow-incomplete-defs = true`。
2. 补全后开 `disallow-untyped-defs = true`。
3. 处理 `warn-return-any`（`dict[str, object]` 取值返回 `Any` 的路径，
   可用 `TypedDict` 替代）。
4. 最后再考虑 `strict = true`。每开一项都应先跑一遍记录存量错误，再决定
   是修还是临时 `ignore_errors`（`ignore_errors` 只在单模块级、且必须写理由）。

## 运行方式

```powershell
# 本地
.venv\Scripts\python.exe -m mypy dupfind
# 或走 pre-commit（与 CI 同一份二进制、同一版本）
pre-commit run mypy --all-files
```

CI 里 `.github/workflows/ci.yml` 的 `test` job 已加入 `python -m mypy dupfind`
步骤，退出码即门禁口径：**0 才算通过**。
