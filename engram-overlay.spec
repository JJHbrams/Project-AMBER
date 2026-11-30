# -*- mode: python ; coding: utf-8 -*-

import json
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)


_version_snapshot_path = Path('build') / 'engram-version.json'
if not _version_snapshot_path.is_file():
    raise FileNotFoundError(f'Version snapshot missing: {_version_snapshot_path}')
_version_snapshot = json.loads(_version_snapshot_path.read_text(encoding='utf-8'))
_version_text = _version_snapshot['version']
_version_tuple = tuple(int(part) for part in _version_text.split('.'))
if len(_version_tuple) != 4:
    raise ValueError(f'Invalid four-part version: {_version_text}')
_windows_version = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_version_tuple,
        prodvers=_version_tuple,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('CompanyName', 'Project AMBER'),
            StringStruct('FileDescription', 'Engram Overlay'),
            StringStruct('FileVersion', _version_text),
            StringStruct('InternalName', 'engram-overlay'),
            StringStruct('OriginalFilename', 'engram-overlay.exe'),
            StringStruct('ProductName', 'Engram Overlay'),
            StringStruct('ProductVersion', _version_text),
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)


def _collect_tcl_tk() -> list[tuple[str, str]]:
    """Bundle Tcl/Tk data files so pyi_rth__tkinter.py can find _tcl_data/_tk_data."""
    candidates = [
        Path(sys.prefix) / 'Library' / 'lib',
        Path(sys.prefix) / 'tcl',
        Path(sys.prefix) / 'lib',
    ]
    items: list[tuple[str, str]] = []
    for base in candidates:
        if not base.exists():
            continue
        for d in base.iterdir():
            if not d.is_dir():
                continue
            n = d.name.lower()
            if n.startswith('tcl') and len(n) > 3 and n[3].isdigit():
                items.append((str(d), '_tcl_data'))
            elif n.startswith('tk') and len(n) > 2 and n[2].isdigit():
                items.append((str(d), '_tk_data'))
        if items:
            break
    return items


_tcl_tk_datas = _collect_tcl_tk()

_native_bubble = Path('native-bubble-shell/target/release/native-bubble-shell.exe')
if not _native_bubble.is_file():
    raise FileNotFoundError('Native bubble shell missing; run installer/build-native-bubble.ps1 first')


def _collect_tk_python_runtime() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Collect tkinter even when PyInstaller's isolated Tcl probe is unreliable.

    Conda's regular Python process can load Tk while PyInstaller's isolated
    helper fails to source init.tcl.  The standard hook then suppresses the
    otherwise valid tkinter package.  We already collect Tcl/Tk scripts above;
    pair them explicitly with the stdlib package and extension module.
    """
    datas: list[tuple[str, str]] = []
    binaries: list[tuple[str, str]] = []
    package = Path(sys.prefix) / 'Lib' / 'tkinter'
    extension = Path(sys.prefix) / 'DLLs' / '_tkinter.pyd'
    if package.is_dir():
        datas.append((str(package), 'tkinter'))
    if extension.is_file():
        binaries.append((str(extension), '.'))
    return datas, binaries


_tk_python_datas, _tk_python_binaries = _collect_tk_python_runtime()


def _collect_character_datas() -> list[tuple[str, str]]:
    """Collect runtime character assets while skipping editor lock files."""
    root = Path("resource") / "character"
    if not root.exists():
        return []

    excluded_suffixes = {".ppt", ".pptx", ".doc", ".docx", ".xls", ".xlsx"}
    items: list[tuple[str, str]] = []
    for src in root.rglob("*"):
        if not src.is_file():
            continue
        if src.name.startswith("~$"):
            continue
        if src.suffix.lower() in excluded_suffixes:
            continue

        rel_parent = src.parent.relative_to(root)
        if str(rel_parent) == ".":
            dest = Path("resource") / "character"
        else:
            dest = Path("resource") / "character" / rel_parent
        items.append((str(src), str(dest)))
    return items


_character_datas = _collect_character_datas()


def _load_model_manifest_module():
    """core/install/model_manifest.py by file path (stdlib only; no app import)."""
    import importlib.util

    path = Path("core") / "install" / "model_manifest.py"
    module_spec = importlib.util.spec_from_file_location("_engram_model_manifest", str(path))
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    return module


def _collect_embedding_model_payload() -> list[tuple[str, str]]:
    """Bundle the complete FP32 embedding model (manifest + every listed file).

    The frozen runtime loads it in place and never downloads.  The build FAILS
    here when any manifest-listed file is missing, extra, corrupt or truncated:
    validate_manifest re-hashes every file (~9 s measured for ~493 MB), so a
    manifest-only bundle can never ship.  A size record (bundle-check.json,
    generated under build/) lets the runtime verify completeness with stat().
    The payload is deliberately NOT part of the app TOC/payload digest
    (core/install/app_payload.py skips it) so runtime-contract never hashes it.
    """
    model_manifest = _load_model_manifest_module()
    model_dir = Path("resource") / "embedding-model"
    manifest = model_dir / model_manifest.MANIFEST_NAME
    if not manifest.is_file():
        raise RuntimeError(f"canonical embedding manifest missing: {manifest}")
    bundle_check = Path("build") / model_manifest.BUNDLE_CHECK_NAME
    model_manifest.write_bundle_check(model_dir, bundle_check)  # raises on any defect
    names = sorted(model_manifest.read_manifest(model_dir)["files"])
    items: list[tuple[str, str]] = [(str(manifest), str(model_dir))]
    for name in names:
        source = model_dir / name
        items.append((str(source), str(model_dir / Path(name).parent)))
    items.append((str(bundle_check), str(model_dir)))
    return items


_embedding_model_datas = _collect_embedding_model_payload()
_streamlit_datas, _streamlit_binaries, _streamlit_hiddenimports = collect_all("streamlit")
_mcp_datas, _mcp_binaries, _mcp_hiddenimports = collect_all("mcp")


a = Analysis(
    ['engram_overlay_entry.py'],
    # scripts/kg 를 추가해 멀티콜 백엔드용 kg_watcher 를 top-level 모듈로 수집한다.
    pathex=['scripts\\kg'],
    binaries=[*_streamlit_binaries, *_mcp_binaries, *_tk_python_binaries, (str(_native_bubble), 'native-bubble-shell')],
    datas=[
        ('resource\\icon.png', 'resource'),
        ('resource\\overlay.png', 'resource'),
        *_character_datas,
        *_embedding_model_datas,
        ('config\\overlay.yaml', 'config'),
        # runtime_config(core/config/runtime_config.py)가 읽는 파일.
        # 누락 시 resolve_runtime_path 가 못 찾아 tools.disabled 등이 조용히 무시된다.
        ('config\\config.yaml', 'config'),
        (str(_version_snapshot_path), '.'),
        # Streamlit executes the dashboard entry as a raw source file.
        ('core\\dashboard\\app.py', 'core\\dashboard'),
        ('core\\dashboard\\assets', 'core\\dashboard\\assets'),
        *_streamlit_datas,
        *_mcp_datas,
        *_tcl_tk_datas,
        *_tk_python_datas,
    ],
    hiddenimports=['core.context.context_builder', 'core.storage.db', 'core.identity', 'core.memory', 'core.context.directives', 'core.identity.reflection', 'core.identity.curiosity', 'core.common.sanitizer', 'core.memory.bus', 'core.config.runtime_config', 'core.config.remote_tokens', 'core.graph.semantic', 'core.graph.semantic.stm_promoter', 'core.graph.semantic.worker', 'core.graph.semantic.client', 'core.graph.semantic.supervisor', 'core.graph.semantic.ops', 'core.graph.semantic.context_ops', 'core.graph.semantic.sync_ops', 'core.graph.semantic.discovery', 'core.graph.semantic.owner_lock', 'core.graph.semantic.semantic_graph', 'core.install.bootstrap', 'core.install.model_manifest', 'core.observability.activity', 'core.context.project_scope', 'core.dashboard.app', 'discord_bot', 'discord_bot.bot', 'tkinterweb', 'tkinterweb_tkhtml', 'mcp_server', 'kg_watcher', 'watchdog', 'watchdog.observers', 'watchdog.observers.read_directory_changes', 'watchdog.events', 'scripts.kg.kg_lint', 'sentence_transformers', 'transformers', 'torch', 'huggingface_hub', 'overlay.bolttagu_editor', 'overlay.native_bolttagu', 'overlay.native_engram_icon', 'overlay.native_mnema', 'overlay.bolttagu_mapping', *_streamlit_hiddenimports, *_mcp_hiddenimports],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['installer\\pyi_rth_engram_tk.py'],
    # Modules proven unloaded by every role: scripts/dev/trace_runtime_modules.py
    # (source-mode sys.modules union of runtime-contract, smoke-check, embedding-check,
    # dashboard AppTest, mcp_server, kg_watcher, overlay.main, mcp_recovery_bridge, ...).
    # Never add a package the trace loads; never exclude bare torch/transformers.
    excludes=[
        'torch.testing._internal.opinfo', 'torch.testing._internal.generated',
        'torch.testing._internal.distributed.rpc',
        'torch.distributed.checkpoint', 'torch.distributed.elastic',
        'torch.distributed.pipelining', 'torch.distributed._tools', 'torch.distributed.optim',
        'torch.ao.ns', 'torch.ao.pruning',
        'torch.utils.benchmark', 'torch.utils.hipify',
        'torch._inductor.codegen', 'torch._inductor.fx_passes', 'torch._inductor.kernel',
        'IPython', 'jedi', 'parso', 'prompt_toolkit', 'traitlets', 'matplotlib_inline',
    ],
    # one-dir 배포에서 지연 import 모듈을 PYZ(zlib)에서 읽다 실패하는 환경을 피한다.
    noarchive=True,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    name='engram-overlay',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],  # UPX 비활성화 — 빌드 속도 우선
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['resource\\icon.ico'],
    version=_windows_version,
)

dashboard_exe = EXE(
    pyz,
    a.scripts,
    [],
    name='engram-dashboard',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['resource\\icon.ico'],
    version=_windows_version,
)

# Console-only standalone bridge (onedir), collected separately from the overlay.
from PyInstaller.utils.hooks import copy_metadata
# Conda keeps extension-module DLLs (libexpat, libssl/libcrypto, libffi …) in
# Library\bin; without conda activation PyInstaller misses them for the small bridge
# graph and the onedir bridge dies at startup ("DLL load failed: pyexpat / _ssl").
# See engram-mcp-bridge.spec.
import os as _os
_conda_bin = Path(sys.prefix) / 'Library' / 'bin'
if _conda_bin.is_dir() and str(_conda_bin).lower() not in _os.environ.get('PATH', '').lower():
    _os.environ['PATH'] = str(_conda_bin) + _os.pathsep + _os.environ.get('PATH', '')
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

# App-owned module/data TOC for the code-only fast path (core/install/app_payload.py).
# Loaded by file path so the spec does not depend on sys.path or import the app.
import importlib.util
_payload_spec = importlib.util.spec_from_file_location(
    '_engram_app_payload', str(Path('core') / 'install' / 'app_payload.py')
)
_payload = importlib.util.module_from_spec(_payload_spec)
sys.modules[_payload_spec.name] = _payload
_payload_spec.loader.exec_module(_payload)
_payload.dump_toc(Path.cwd(), a, bridge_a, Path('build') / _payload.TOC_NAME)

bridge_exe = EXE(
    PYZ(bridge_a.pure), bridge_a.scripts, [],
    exclude_binaries=True,
    name='engram-mcp-bridge', console=True, debug=False, upx=False, strip=False,
    icon=['resource\\icon.ico'],
)

# The bridge is onedir and gets its own folder (dist/engram-mcp-bridge) instead of
# sharing the overlay's _internal: the installer places it in a per-version folder
# so a running client session never blocks an upgrade. build-overlay.ps1 moves this
# folder to <artifact>/bridge.
bridge_coll = COLLECT(
    bridge_exe,
    bridge_a.binaries,
    bridge_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='engram-mcp-bridge',
)

coll = COLLECT(
    exe,
    dashboard_exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='engram-overlay',
)
