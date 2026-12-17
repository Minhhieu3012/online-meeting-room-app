# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for HPH-Meet-Server (TCP + UDP + WebSocket Gateway)."""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
ICON_PATH = ROOT / "client" / "assets" / "hph_logo.ico"

EXCLUDES = [
    # Server does not need GUI / camera / audio libraries
    "tkinter",
    "_tkinter",
    "PIL",
    "cv2",
    "numpy",
    "pyaudio",
    # Exclude unrelated packages that may exist in a developer's global Python
    "django",
    "rest_framework",
    "fastapi",
    "starlette",
    "uvicorn",
    "sqlalchemy",
    "alembic",
    "selenium",
    "pygame",
    "pytest",
    "_pytest",
    "pymysql",
    "mysql",
    "MySQLdb",
    "psycopg",
    "psycopg2",
    "pyodbc",
    "elasticsearch",
    "elastic_transport",
    "redis",
    "aiohttp",
    "httpx",
    "matplotlib",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
    "notebook",
    "unittest",
]

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=[
        "server",
        "server.auth",
        "server.config",
        "server.protocol",
        "server.rooms",
        "server.routing",
        "server.tcp_server",
        "server.tcp_state",
        "server.tls",
        "server.udp_server",
        "server.utils",
        "gateway",
        "gateway.ws_gateway",
        "websockets",
        "websockets.asyncio.server",
        "cryptography",
        "cryptography.hazmat.primitives.ciphers.aead",
        "cryptography.x509",
        "cryptography.hazmat.primitives.asymmetric.rsa",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="HPH-Meet-Server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    icon=str(ICON_PATH) if ICON_PATH.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="HPH-Meet-Server",
)
