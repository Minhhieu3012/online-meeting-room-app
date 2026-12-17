# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec for HPH-Meet-Client (Windows GUI, no console)."""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
ICON_PATH = ROOT / "client" / "assets" / "hph_logo.ico"

EXCLUDES = [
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
    [str(ROOT / "client" / "__main__.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "client" / "assets"), "client/assets"),
    ],
    hiddenimports=[
        "client",
        "client.app",
        "client.config",
        "client.theme",
        "client.gui_login",
        "client.gui_lobby",
        "client.gui_room",
        "media",
        "media.voice_chat",
        "media.video_call",
        "server.tls",
        "server.utils",
        "PIL._tkinter_finder",
        "cv2",
        "numpy",
        "pyaudio",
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
    name="HPH-Meet-Client",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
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
    name="HPH-Meet-Client",
)
