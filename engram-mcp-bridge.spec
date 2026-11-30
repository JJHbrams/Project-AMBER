# Console-only standalone bridge (onedir). engram-overlay.spec carries the same definition.
import sys
from pathlib import Path
from PyInstaller.utils.hooks import copy_metadata

import os

# Conda keeps extension-module DLLs (libexpat, libssl/libcrypto, libffi …) in
# Library\bin. When PyInstaller runs without conda activation that folder is not on
# PATH, dependency analysis misses them, and the onedir bridge dies at startup
# ("DLL load failed: pyexpat / _ssl"). Put it on PATH for the analysis.
_conda_bin = Path(sys.prefix) / 'Library' / 'bin'
if _conda_bin.is_dir() and str(_conda_bin).lower() not in os.environ.get('PATH', '').lower():
    os.environ['PATH'] = str(_conda_bin) + os.pathsep + os.environ.get('PATH', '')
_bridge_conda_dlls = [
    (str(p), '.') for p in (Path(sys.prefix) / 'Library' / 'bin' / n for n in ('libexpat.dll', 'expat.dll'))
    if p.is_file()
]
bridge_a = Analysis(
    ['scripts/engram_mcp_bridge.py'], pathex=['.'],
    binaries=_bridge_conda_dlls, datas=copy_metadata('mcp'),
    hiddenimports=['anyio._backends._asyncio', 'core.install.mcp_bridge_config'],
    hookspath=[], runtime_hooks=[],
    excludes=['tkinter', 'torch', 'transformers', 'numpy', 'pandas', 'streamlit'],
    noarchive=False,
)
bridge_exe = EXE(
    PYZ(bridge_a.pure), bridge_a.scripts, [],
    exclude_binaries=True,
    name='engram-mcp-bridge', console=True, debug=False, upx=False, strip=False,
    icon=['resource\\icon.ico'],
)

# onedir: Python runs inside engram-mcp-bridge.exe itself, so one client session is
# exactly one process and nothing is unpacked into %TEMP%\_MEIxxxx.
bridge_coll = COLLECT(
    bridge_exe,
    bridge_a.binaries,
    bridge_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='engram-mcp-bridge',
)
