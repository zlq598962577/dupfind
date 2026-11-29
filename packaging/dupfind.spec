# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：onedir + 两个入口。

用 onedir 而不是 onefile：onefile 每次启动都要把整个包解压到 %TEMP%，
启动慢 2–5 秒，且自解压行为更容易被杀软误报。
"""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent

a = Analysis(
    [str(ROOT / "packaging" / "entry_app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(ROOT / "dupfind" / "web" / "static"), "dupfind/web/static")],
    hiddenimports=[
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "pytest"],
    noarchive=False,
)

cli = Analysis(
    [str(ROOT / "packaging" / "entry_cli.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "pytest", "fastapi", "uvicorn"],
    noarchive=False,
)

pyz = PYZ(a.pure)
cli_pyz = PYZ(cli.pure)

exe_app = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="dupfind",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

exe_cli = EXE(
    cli_pyz,
    cli.scripts,
    [],
    exclude_binaries=True,
    name="dupfind-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe_app,
    a.binaries,
    a.datas,
    exe_cli,
    cli.binaries,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="dupfind",
)
