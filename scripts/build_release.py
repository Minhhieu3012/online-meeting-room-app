#!/usr/bin/env python3
"""Build --onedir Windows executables for HPH Meet and package them into release .zip archives.

Usage:
    python scripts/build_release.py
    python scripts/build_release.py --version v1.0.0
    python scripts/build_release.py --target client
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "client" / "assets"
LOGO_PNG = ASSETS_DIR / "hph_logo.png"
LOGO_ICO = ASSETS_DIR / "hph_logo.ico"
SPEC_DIR = ROOT / "packaging"
DIST_DIR = ROOT / "dist"
RELEASE_DIR = ROOT / "release"

TARGETS = {
    "client": ("HPH-Meet-Client", SPEC_DIR / "hph_meet_client.spec"),
    "server": ("HPH-Meet-Server", SPEC_DIR / "hph_meet_server.spec"),
}


def ensure_ico() -> None:
    if LOGO_ICO.exists() or not LOGO_PNG.exists():
        return
    try:
        from PIL import Image

        with Image.open(LOGO_PNG) as im:
            im.convert("RGBA").save(
                LOGO_ICO,
                format="ICO",
                sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            )
        print(f"[build] Generated icon: {LOGO_ICO}")
    except Exception as exc:
        print(f"[build] Warning: could not generate .ico ({exc}); continuing without icon")


def run_pyinstaller(spec_path: Path) -> None:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(ROOT / "build"),
        str(spec_path),
    ]
    print(f"[build] Running: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def zip_directory(src_dir: Path, zip_path: Path) -> None:
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Expected build directory not found: {src_dir}")
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(src_dir.name) / file_path.relative_to(src_dir)
                zf.write(file_path, arcname.as_posix())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build HPH Meet Windows --onedir .zip releases")
    parser.add_argument(
        "--target",
        choices=["all", "client", "server"],
        default="all",
        help="Which binary to build (default: all)",
    )
    parser.add_argument(
        "--version",
        default="",
        help="Optional release version tag included in zip filenames (e.g. v1.0.0)",
    )
    args = parser.parse_args()

    ensure_ico()
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)

    selected = list(TARGETS.keys()) if args.target == "all" else [args.target]
    suffix = f"-{args.version.strip()}" if args.version.strip() else ""
    built_zips: list[Path] = []

    for key in selected:
        app_name, spec_path = TARGETS[key]
        run_pyinstaller(spec_path)
        src_dir = DIST_DIR / app_name
        zip_path = RELEASE_DIR / f"{app_name}{suffix}-win64.zip"
        zip_directory(src_dir, zip_path)
        built_zips.append(zip_path)

    checksum_lines: list[str] = []
    print("\n=== Release Archives Ready ===")
    for zp in built_zips:
        digest = sha256_file(zp)
        size_mb = zp.stat().st_size / (1024 * 1024)
        checksum_lines.append(f"{digest}  {zp.name}")
        print(f"  {zp.name:42s} {size_mb:6.2f} MB  sha256:{digest[:16]}...")

    sums_path = RELEASE_DIR / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    print(f"  Checksums written to: {sums_path}")


if __name__ == "__main__":
    main()
