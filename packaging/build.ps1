# 构建安装包：PyInstaller 打包 → Inno Setup 编译
# 用法：powershell -ExecutionPolicy Bypass -File packaging\build.ps1
param(
    [string]$Version = "0.2.0",
    # worktree / 外部虚拟环境场景：显式指定解释器，默认用仓库根的 .venv
    [string]$Python = "",
    [switch]$SkipTests,
    [switch]$SkipSmoke
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

if (-not $Python) {
    $Python = Join-Path $Root ".venv\Scripts\python.exe"
}
if (-not (Test-Path $Python)) {
    throw "找不到 Python 解释器：$Python。请先创建虚拟环境，或用 -Python 指定解释器"
}

$Iscc = Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $Iscc)) {
    $Iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
}
if (-not (Test-Path $Iscc)) {
    throw "找不到 ISCC.exe，请先安装 Inno Setup 6（winget install JRSoftware.InnoSetup）"
}

if (-not $SkipTests) {
    Write-Host "==> 运行测试" -ForegroundColor Cyan
    & $Python -m pytest -q --basetemp="$Root\.pytest-tmp-build"
    if ($LASTEXITCODE -ne 0) { throw "测试失败，已中止打包" }
    & $Python -m ruff check dupfind tests --select E,F,W,B,UP --ignore E501,B008
    if ($LASTEXITCODE -ne 0) { throw "ruff 未通过，已中止打包" }
}

Write-Host "==> PyInstaller 打包" -ForegroundColor Cyan
& $Python -m PyInstaller packaging\dupfind.spec --noconfirm --distpath dist --workpath build\pyinstaller
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败" }

Write-Host "==> 冒烟：CLI 版本号" -ForegroundColor Cyan
$cli = Join-Path $Root "dist\dupfind\dupfind-cli.exe"
$output = & $cli version
if ($LASTEXITCODE -ne 0) { throw "打包后的 dupfind-cli.exe 无法运行" }
Write-Host "    $output"

Write-Host "==> Inno Setup 编译" -ForegroundColor Cyan
& $Iscc "packaging\dupfind.iss" "/DAppVersion=$Version"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup 编译失败" }

$installer = Join-Path $Root "dist\installer\dupfind-$Version-setup.exe"
if (-not (Test-Path $installer)) { throw "未生成安装包: $installer" }
$size = [math]::Round((Get-Item $installer).Length / 1MB, 1)
Write-Host "==> 安装包: $installer（$size MB）" -ForegroundColor Green

if (-not $SkipSmoke) {
    Write-Host "==> 冒烟：静默安装 / 运行 / 卸载" -ForegroundColor Cyan
    & $Python packaging\smoke_packaged.py $installer
    if ($LASTEXITCODE -ne 0) { throw "打包冒烟失败" }
}

Write-Host "==> 完成" -ForegroundColor Green
