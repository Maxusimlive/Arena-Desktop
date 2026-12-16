# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for Arena.ai Desktop on Linux — same app as the Windows
spec (pywebview window over the local Flask UI), built for the Linux host.

Differences from arena-cli.spec (Windows-only pieces):
  * no .ico icon / version_info.txt (Windows resources)
  * console=True, so the build can be smoke-tested from a terminal
  * Windows-only hidden imports removed (winforms, clr, pythonnet, pystray._win32)
  * the local model engine is bundled (local-engine/ plus a Node binary),
    so the 'local' provider works on a machine with no Node installed
"""

import os
import platform

_HOST_ARCH = (os.environ.get("ARENA_TARGET_ARCH") or platform.machine() or "").lower()
_IS_ARM64 = _HOST_ARCH in ("arm64", "aarch64")
_EXE_NAME = "Arena-Desktop-arm64" if _IS_ARM64 else "Arena-Desktop"

# The Node binary that runs the local model engine. Bundled next to the
# engine so the packaged app needs no system Node.
_NODE_BIN = os.environ.get("ARENA_NODE_BIN") or "/usr/local/bin/node"
_NODE_BINARIES = [(_NODE_BIN, "node")] if os.path.isfile(_NODE_BIN) else []

a = Analysis(
    ['arena-cli.py'],
    pathex=['.'],
    binaries=_NODE_BINARIES,
    datas=[
        ('arena/web/static', 'arena/web/static'),
        ('assets/logo.svg', 'assets'),
        ('assets/logo.png', 'assets'),
        ('assets/arena-cli.ico', 'assets'),
        # The local model engine: JS service, vendored zod, no system Node needed.
        ('local-engine', 'local-engine'),
    ],
    hiddenimports=[
        'arena',
        'arena.cli',
        'arena.api',
        'arena.auth',
        'arena.config',
        'arena.console',
        'arena.menu',
        'arena.models',
        'arena.desktop',
        'arena.google_ai',
        'arena.google_http',
        'arena.orchestrator_mcp',
        'arena.desktop_connectors',
        'arena.deep_links',
        'arena.web',
        'arena.web.app',
        'arena.contracts',
        'arena.crypto',
        'arena.connectors',
        'arena.history_sync',
        'arena.native_agent',
        'arena.native_subagents',
        'arena.permissions',
        'arena.agent',
        'arena.workspace',
        'arena.engine',
        'arena.local_engine',
        'arena.tools',
        'arena.tools.base',
        'arena.tools.file_tools',
        'arena.tools.shell_tools',
        'arena.tools.browser_mcp',
        'arena.tools.mcp',
        'arena.ui',
        'arena.ui.banner',
        'arena.ui.chat_box',
        'arena.ui.markdown',
        'arena.ui.theme',
        'rich',
        'rich.panel',
        'rich.table',
        'rich.text',
        'rich.markdown',
        'rich.syntax',
        'rich.console',
        'requests',
        'websocket',
        'flask',
        'flask.json',
        'flask.templating',
        'jinja2',
        'markupsafe',
        'werkzeug',
        'webview',
        'bottle',
        'proxy_tools',
        'typing_extensions',
        'pystray',
        'PIL',
        'PIL.Image',
        'cryptography.hazmat.primitives.ciphers.aead',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy', 'pandas', 'scipy'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=_EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Disable UPX across all architectures: UPX-packed PyInstaller onefile
    # bootloaders frequently trigger Chrome Safe Browsing / Defender false positives.
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
